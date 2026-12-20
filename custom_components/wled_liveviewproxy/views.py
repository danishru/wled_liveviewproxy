import asyncio
import json
import logging
from aiohttp import ClientSession, WSMsgType, web
from homeassistant.components.http import HomeAssistantView
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

def process_binary(data: bytes) -> str:
    """
    Преобразует бинарные данные от WLED в строку, содержащую только цвета для CSS‑градиента.
    Если первый байт не равен 76 (ASCII 'L'), возвращает пустую строку.
    """
    if len(data) < 2 or data[0] != 76:
        return ""
    offset = 4 if data[1] == 2 else 2
    colors = []
    for i in range(offset, len(data), 3):
        if i + 2 < len(data):
            colors.append("rgb({},{},{})".format(data[i], data[i+1], data[i+2]))
    # Возвращаем только список цветов через запятую (без указания угла)
    gradient_colors = ",".join(colors)
    return gradient_colors

PREVIEW_GRACE_SECONDS = 5


def _cancel_expiry(entry):
    handle = entry.pop("preview_expiry", None)
    if handle:
        handle.cancel()


def _start_preview(entry):
    connections = entry["connections"]
    task = connections.get("wled_task")
    if task is not None:
        # A returning viewer may arrive while the old socket is closing.
        # Its done callback starts the replacement after cleanup finishes.
        return
    task = asyncio.create_task(connect_wled_for_entry(entry["wled_ip"], entry))
    connections["wled_task"] = task

    def finished(done):
        if connections["wled_task"] is not done:
            return
        connections["wled_task"] = None
        if entry.get("unloading"):
            return
        if done.cancelled() and connections["client_ws_list"]:
            _start_preview(entry)

    task.add_done_callback(finished)


def _expire_preview(entry):
    entry.pop("preview_expiry", None)
    connections = entry["connections"]
    if not connections["client_ws_list"] and (task := connections.get("wled_task")):
        task.cancel()


def _remove_viewer(entry, viewer):
    clients = entry["connections"]["client_ws_list"]
    if viewer not in clients:
        return
    clients.remove(viewer)
    if not clients and not entry.get("unloading"):
        entry["preview_expiry"] = asyncio.get_running_loop().call_later(
            PREVIEW_GRACE_SECONDS, _expire_preview, entry
        )


async def shutdown_preview(entry):
    """Stop only this entry's preview, including any pending handshake."""
    entry["unloading"] = True
    _cancel_expiry(entry)
    connections = entry["connections"]
    clients = connections["client_ws_list"][:]
    connections["client_ws_list"].clear()
    tasks = list(entry.get("updates", ()))
    if task := connections.get("wled_task"):
        tasks.append(task)
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, *(ws.close() for ws in clients), return_exceptions=True)


def schedule_update_state(wled_ip, entry, delay=10):
    if entry.get("unloading"):
        return
    if timer := entry.get("update_timer"):
        timer.cancel()

    async def refresh():
        await asyncio.sleep(delay)
        await update_device_state(wled_ip, entry)

    task = entry["update_timer"] = asyncio.create_task(refresh())
    updates = entry.setdefault("updates", set())
    updates.add(task)
    task.add_done_callback(updates.discard)


async def connect_wled_for_entry(wled_ip: str, entry_data: dict):
    """
    Устанавливает соединение с WLED по заданному IP и ретранслирует данные всем активным клиентам для данной записи.
    
    Если приходит текстовое сообщение, оно парсится как JSON. При наличии ключей "state" и "info"
    обновляет entry_data["device_state"]. Такие сообщения не отправляются клиентам.
    
    Если приходит бинарное сообщение, оно преобразуется функцией process_binary в строку с цветами и отправляется всем клиентам.
    """
    connections = entry_data["connections"]
    entry_id = entry_data.get("entry_id", "unknown")
    if entry_data.get("unloading"):
        _LOGGER.debug("[%s] Entry unloading. Exiting connect_wled_for_entry.", entry_id)
        return
    try:
        async with ClientSession() as session:
            _LOGGER.debug("[%s] Attempting to connect to WLED at ws://%s/ws for this entry...", entry_id, wled_ip)
            async with asyncio.timeout(5):
                ws = await session.ws_connect(f"ws://{wled_ip}/ws")
            connections["wled_ws"] = ws
            try:
                await ws.send_json({"lv": True})
                # The last viewer schedules cancellation after the grace period.
                while True:
                    try:
                        # Ожидаем сообщение от WLED с таймаутом 5 секунд
                        msg = await asyncio.wait_for(ws.receive(), timeout=5)
                    except asyncio.TimeoutError:
                        _LOGGER.debug("[%s] No message received in 5 seconds. Exiting connection.", entry_id)
                        break

                    if msg.type == WSMsgType.TEXT:
                        data = msg.data
                        # Пытаемся разобрать текстовое сообщение как JSON
                        try:
                            json_data = json.loads(data)
                            if "state" in json_data and "info" in json_data:
                                entry_data["device_state"] = json_data
                                _LOGGER.debug("[%s] Updated device state via live preview.", entry_id)
                        except Exception as e:
                            _LOGGER.error("[%s] Error parsing JSON in TEXT message: %s", entry_id, e)
                        # Не ретранслируем текстовое сообщение клиентам
                        continue
                    elif msg.type == WSMsgType.BINARY:
                        data = process_binary(msg.data)
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                        _LOGGER.debug("[%s] WLED reported CLOSED/ERROR message. Exiting connection.", entry_id)
                        break
                    else:
                        data = ""

                    if data:
                        # Рассылаем данные всем активным клиентам для данной записи
                        for client in list(connections["client_ws_list"]):
                            try:
                                await client.send_str(data)
                            except Exception:
                                _remove_viewer(entry_data, client)
                                await client.close()
            finally:
                await ws.close()
    except Exception as e:
        _LOGGER.error("[%s] Error connecting to WLED: %s", entry_id, str(e))
    finally:
        connections["wled_ws"] = None
        _LOGGER.debug("[%s] WLED connection lost or not established for this entry. Not auto-reconnecting.", entry_id)

class WledWSView(HomeAssistantView):
    """
    WebSocket-эндпоинт для HA, позволяющий клиентам получать данные от WLED.
    При подключении клиента обновляется его heartbeat.
    Если соединение с WLED отсутствует, оно запускается, когда появляется новый клиент.
    
    Данные для каждой записи хранятся в hass.data[DOMAIN][entry_id] как единая структура с ключами:
      - "connections": для WS-соединения и списка клиентов.
      - "device_state": для хранения последнего полного JSON‑состояния.
    """
    url = "/api/wled_ws/{entry_id}"
    name = "api:wled_ws"
    requires_auth = False

    async def get(self, request: web.Request, entry_id) -> web.WebSocketResponse:
        hass = request.app["hass"]
        domain_data = hass.data[DOMAIN]
        entry = domain_data.get(entry_id)
        if not entry or entry.get("unloading") or not entry.get("wled_ip"):
            raise web.HTTPNotFound()

        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        if entry.get("unloading"):
            await ws.close()
            return ws

        _cancel_expiry(entry)
        clients = entry["connections"]["client_ws_list"]
        clients.append(ws)
        try:
            _start_preview(entry)
            schedule_update_state(entry["wled_ip"], entry, 0 if len(clients) == 1 else 10)
            async for _ in ws:
                # The browser only consumes frames. aiohttp handles ping/pong.
                pass
        finally:
            _remove_viewer(entry, ws)
            schedule_update_state(entry["wled_ip"], entry)
        return ws


async def update_device_state(wled_ip: str, entry_data: dict):
    try:
        async with ClientSession() as session:
            _LOGGER.debug("[%s] Updating device state from WLED at ws://%s/ws...", entry_data.get("entry_id", "unknown"), wled_ip)
            ws = await asyncio.wait_for(session.ws_connect(f"ws://{wled_ip}/ws"), timeout=5)
            await ws.send_str('{"v": true}')
            msg = await asyncio.wait_for(ws.receive(), timeout=10)
            if msg.type == WSMsgType.TEXT:
                try:
                    json_data = json.loads(msg.data)
                    if "state" in json_data and "info" in json_data:
                        entry_data["device_state"] = json_data
                        _LOGGER.debug("[%s] Device state updated via {'v': true} command.", entry_data.get("entry_id", "unknown"))
                except Exception as e:
                    _LOGGER.error("[%s] Error parsing JSON in update_device_state: %s", entry_data.get("entry_id", "unknown"), e)
            await ws.close()
    except Exception as e:
        _LOGGER.error("[%s] Error updating device state: %s", entry_data.get("entry_id", "unknown"), e)