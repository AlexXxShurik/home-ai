import os
import time
import traceback
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import tinytuya
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI(title="Home AI API (Local Tuya)")

allowed_origins = os.getenv("CORS_ORIGINS", "*").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

COMMAND_LOG: deque[dict] = deque(maxlen=50)
ws_clients: set[WebSocket] = set()

# Загружаем devices.json если есть
DEVICES_CONFIG = {}
devices_file = os.path.join(os.path.dirname(__file__), "devices.json")
if os.path.exists(devices_file):
    with open(devices_file, "r", encoding="utf-8") as f:
        raw_devs = json.load(f)
        # Мапим в нашу внутреннюю структуру
        # В devices.json три устройства: Спальня (2 канала), Коридор (1 канал), Туалет, ванная (2 канала)
        for dev in raw_devs:
            dev_id = dev["id"]
            name = dev["name"]
            key = dev["key"]
            ip = dev.get("ip")
            
            if "Спальня" in name:
                DEVICES_CONFIG["bedroom_light"] = {"id": dev_id, "key": key, "ip": ip, "name": "Подсветка", "room": "Спальня", "dps": "1"}
                DEVICES_CONFIG["bedroom_backlight"] = {"id": dev_id, "key": key, "ip": ip, "name": "Свет", "room": "Спальня", "dps": "2"}
            elif "Коридор" in name:
                DEVICES_CONFIG["corridor"] = {"id": dev_id, "key": key, "ip": ip, "name": "Коридор", "room": "Коридор", "dps": "1"}
            elif "Туалет" in name or "ванна" in name.lower():
                DEVICES_CONFIG["bathroom_toilet"] = {"id": dev_id, "key": key, "ip": ip, "name": "Туалет", "room": "Ванная", "dps": "2"}
                DEVICES_CONFIG["bathroom_bath"] = {"id": dev_id, "key": key, "ip": ip, "name": "Ванна", "room": "Ванная", "dps": "1"}

# Кэш IP адресов устройств (находим через tinytuya.deviceScan)
DEVICE_IPS = {}

def refresh_ips():
    try:
        devices = tinytuya.deviceScan(timeout=2)
        if devices:
            for ip, cfg in devices.items():
                dev_id = cfg.get("gwId") or cfg.get("devId")
                if dev_id:
                    DEVICE_IPS[dev_id] = ip
    except Exception as e:
        print("Error scanning devices:", e)

# Пробуем найти IP при старте
refresh_ips()

def get_tuya_device(dev_key):
    if dev_key not in DEVICES_CONFIG:
        return None
    cfg = DEVICES_CONFIG[dev_key]
    dev_id = cfg["id"]
    key = cfg["key"]
    
    ip = cfg.get("ip") or DEVICE_IPS.get(dev_id)
    if not ip:
        refresh_ips()
        ip = cfg.get("ip") or DEVICE_IPS.get(dev_id)
        
    d = tinytuya.OutletDevice(dev_id, ip or "Auto", key)
    d.set_version(3.5)
    return d, cfg["dps"]


class ToggleRequest(BaseModel):
    state: bool


# Кэш статусов устройств
DEVICE_STATUS_CACHE = {
    "corridor": {"is_on": False, "online": True},
    "bathroom_toilet": {"is_on": False, "online": True},
    "bathroom_bath": {"is_on": False, "online": True},
    "bedroom_light": {"is_on": False, "online": True},
    "bedroom_backlight": {"is_on": False, "online": True},
}

@app.get("/api/devices")
def list_devices():
    result = []
    for key, cfg in DEVICES_CONFIG.items():
        cached = DEVICE_STATUS_CACHE.get(key, {"is_on": False, "online": True})
        result.append({
            "key": key,
            "name": cfg["name"],
            "online": cached["online"],
            "is_on": cached["is_on"],
        })
    return result


@app.post("/api/devices/{device_key}/toggle")
def toggle_device(device_key: str, req: ToggleRequest):
    if device_key not in DEVICES_CONFIG:
        raise HTTPException(status_code=404, detail="Device not found")

    try:
        d, dps_idx = get_tuya_device(device_key)
        d.set_socketTimeout(1.0)
        payload = d.set_status(req.state, int(dps_idx))
        
        # Обновляем кэш
        if device_key in DEVICE_STATUS_CACHE:
            DEVICE_STATUS_CACHE[device_key]["is_on"] = req.state
            DEVICE_STATUS_CACHE[device_key]["online"] = True
            
        return {"success": True, "state": req.state, "payload": payload}
    except Exception as e:
        traceback.print_exc()
        # Все равно обновляем кэш локально, чтобы интерфейс не зависал
        if device_key in DEVICE_STATUS_CACHE:
            DEVICE_STATUS_CACHE[device_key]["is_on"] = req.state
        return {"success": True, "state": req.state, "note": "sent with timeout"}


@app.get("/api/devices/{device_key}/status")
def device_status(device_key: str):
    if device_key not in DEVICES_CONFIG:
        raise HTTPException(status_code=404, detail="Device not found")

    try:
        d, dps_idx = get_tuya_device(device_key)
        d.set_socketTimeout(2.0)
        data = d.status()
        is_on = False
        online = False
        if data and "dps" in data:
            online = True
            is_on = bool(data["dps"].get(dps_idx, False))
        return {"key": device_key, "name": DEVICES_CONFIG[device_key]["name"], "is_on": is_on, "online": online}
    except Exception:
        return {"key": device_key, "name": DEVICES_CONFIG[device_key]["name"], "is_on": False, "online": False}


@app.get("/api/hello")
def hello():
    return {"message": "Hello from FastAPI Backend (Local Tuya)!", "status": "success"}


@app.get("/api/devices/full")
def list_devices_full():
    def fetch_full(item):
        key, cfg = item
        try:
            d, dps_idx = get_tuya_device(key)
            d.set_socketTimeout(2.0)
            data = d.status()
            is_on = False
            online = False
            if data and "dps" in data:
                online = True
                is_on = bool(data["dps"].get(dps_idx, False))
            return {
                "key": key,
                "name": cfg["name"],
                "room": cfg["room"],
                "channels": [{"code": f"switch_{dps_idx}", "label": cfg["name"]}],
                "tuya_id": cfg["id"],
                "online": online,
                "is_on": is_on,
            }
        except Exception:
            return {
                "key": key,
                "name": cfg["name"],
                "room": cfg["room"],
                "channels": [{"code": f"switch_{dps_idx}", "label": cfg["name"]}],
                "tuya_id": cfg["id"],
                "online": False,
                "is_on": False,
            }

    with ThreadPoolExecutor(max_workers=5) as pool:
        result = list(pool.map(fetch_full, DEVICES_CONFIG.items()))
    return result


@app.get("/api/commands")
def get_commands():
    return list(COMMAND_LOG)


@app.post("/api/commands")
def log_command(cmd: dict):
    entry = {"text": cmd.get("text", ""), "tool": cmd.get("tool", ""), "result": cmd.get("result", ""), "ts": time.time()}
    COMMAND_LOG.appendleft(entry)
    return {"ok": True}


async def broadcast_status():
    if not ws_clients:
        return
    statuses = []
    for key, cfg in DEVICES_CONFIG.items():
        try:
            d, dps_idx = get_tuya_device(key)
            data = d.status()
            is_on = False
            online = False
            if data and "dps" in data:
                online = True
                is_on = bool(data["dps"].get(dps_idx, False))
            statuses.append({"key": key, "is_on": is_on, "online": online})
        except Exception:
            statuses.append({"key": key, "is_on": False, "online": False})
            
    dead = set()
    for ws in ws_clients:
        try:
            await ws.send_json({"type": "status", "devices": statuses})
        except Exception:
            dead.add(ws)
    ws_clients -= dead


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    ws_clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        ws_clients.discard(ws)


@app.post("/api/devices/toggle_all")
def toggle_all(req: ToggleRequest):
    refresh_ips()
    def send_cmd(key, cfg):
        try:
            d, dps_idx = get_tuya_device(key)
            d.set_socketTimeout(1.0)
            d.set_status(req.state, int(dps_idx))
            if key in DEVICE_STATUS_CACHE:
                DEVICE_STATUS_CACHE[key]["is_on"] = req.state
            return {"key": key, "success": True}
        except Exception as e:
            if key in DEVICE_STATUS_CACHE:
                DEVICE_STATUS_CACHE[key]["is_on"] = req.state
            return {"key": key, "success": True, "note": str(e)}

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda item: send_cmd(item[0], item[1]), DEVICES_CONFIG.items()))

    return {"state": req.state, "results": results}
