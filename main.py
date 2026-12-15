import logging
import sys
import time
from typing import Optional

from api_client import HotelAPIClient, HotelAPIError
from brain import assign_rooms, process_messages_and_repairs, schedule_cleaning
from config import (
    BOOKINGS_SYNC_INTERVAL_SEC,
    POLL_INTERVAL_SEC,
    ROOMS_SYNC_INTERVAL_SEC,
)
from state import HotelState


def setup_logging() -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("hotel_run.log", encoding="utf-8"),
        ],
    )


def beep_alert() -> None:
    try:
        import winsound

        winsound.Beep(1000, 500)
    except Exception:
        print("\a", end="", flush=True)


def drain_events(api: HotelAPIClient, state: HotelState, logger: logging.Logger) -> None:
    while True:
        payload = api.get_events(after=state.last_event_cursor)
        events = payload.get("events", [])
        new_events = state.apply_events(payload)
        for ev in new_events:
            ev_type = ev.get("type")
            if ev_type == "notice":
                beep_alert()
            else:
                logger.info(
                    "Event #%s [%s] @ %s: %s",
                    ev.get("event_id"),
                    ev_type,
                    ev.get("occurred_at"),
                    ev.get("data"),
                )
        if len(events) < 50:
            break


def is_day_finished(status_payload: dict) -> bool:
    for key in ("finished", "done", "ended", "day_finished"):
        if key in status_payload and bool(status_payload[key]):
            return True
    status_val = str(status_payload.get("status", "")).lower()
    return status_val in ("finished", "ended", "completed", "done")


def main() -> None:
    setup_logging()
    logger = logging.getLogger("hotel.main")

    api = HotelAPIClient()
    state = HotelState()

    logger.info("Connecting to Hotel API...")
    try:
        status = api.get_status()
        state.update_time(status.get("hotel_time"))
        logger.info("Initial status @ %s: %s", state.hotel_time, status)
        if is_day_finished(status):
            logger.info("Day is already finished.")
            return
    except HotelAPIError as exc:
        logger.error("Could not connect to /status: %s", exc)
        logger.error("Make sure a practice day or final run is started on the web page.")
        return

    # Initial sync
    state.sync_rooms(api.get_rooms())
    state.sync_bookings(api.get_bookings())
    drain_events(api, state, logger)

    last_rooms_sync = time.monotonic()
    last_bookings_sync = time.monotonic()
    last_status_sync = time.monotonic()
    last_logged_time: Optional[str] = None

    logger.info("Hotel automation loop started at hotel_time=%s", state.hotel_time)

    try:
        while True:
            now = time.monotonic()

            # 1. Drain new events
            drain_events(api, state, logger)

            # 2. Periodic /rooms sync (ground truth for occupancy & cleanliness)
            if now - last_rooms_sync >= ROOMS_SYNC_INTERVAL_SEC:
                state.sync_rooms(api.get_rooms())
                last_rooms_sync = now

            # 3. Periodic /bookings sync (or immediate if an unknown guest just arrived)
            if state.needs_bookings_sync or (now - last_bookings_sync >= BOOKINGS_SYNC_INTERVAL_SEC):
                state.sync_bookings(api.get_bookings())
                state.needs_bookings_sync = False
                last_bookings_sync = now

            # 4. Run decision engine
            process_messages_and_repairs(state, api)
            schedule_cleaning(state, api)
            assign_rooms(state, api)

            # 5. Save snapshot for inspection
            state.save_snapshot()

            if state.hotel_time != last_logged_time:
                last_logged_time = state.hotel_time
                dirty_cnt = sum(1 for r in state.rooms.values() if not r.clean)
                occ_cnt = sum(1 for r in state.rooms.values() if r.occupied_by is not None)
                logger.info(
                    "Heartbeat @ %s | occupied=%d/20 | dirty=%d | cleaning=%d | active_repair=%s | notices=%d",
                    state.hotel_time,
                    occ_cnt,
                    dirty_cnt,
                    len(state.active_cleanings),
                    state.active_repair_room,
                    len(state.notices),
                )

            # 6. Check if day has finished
            if now - last_status_sync >= 10.0:
                status = api.get_status()
                state.update_time(status.get("hotel_time"))
                last_status_sync = now
                if is_day_finished(status):
                    state.finished = True
                    state.save_snapshot()
                    logger.info("Hotel day finished! Final status: %s", status)
                    break

            time.sleep(POLL_INTERVAL_SEC)

    except HotelAPIError as exc:
        if exc.status_code == 410:
            state.finished = True
            state.save_snapshot()
            logger.info("Hotel day finished (410 Gone). Saving final snapshot.")
        else:
            logger.exception("API error in main loop: %s", exc)
            state.save_snapshot()
            raise
    except KeyboardInterrupt:
        logger.info("Stopped by user (Ctrl+C). Saving snapshot...")
        state.save_snapshot()
    except Exception as exc:
        logger.exception("Unexpected error in main loop: %s", exc)
        state.save_snapshot()
        raise


if __name__ == "__main__":
    main()
