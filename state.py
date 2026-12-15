from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Set

from config import ROOM_SIZE_RANK

logger = logging.getLogger("hotel.state")


def parse_hotel_minutes(time_str: Optional[str]) -> Optional[int]:
    """Convert 'HH:MM' or '3:55pm' (or '...THH:MM...') into minutes since 00:00."""
    if not time_str:
        return None
    s = str(time_str).strip().lower()
    m = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)?", s)
    if not m:
        return None
    hours, mins = int(m.group(1)), int(m.group(2))
    ampm = m.group(3)
    if ampm == "pm" and hours < 12:
        hours += 12
    elif ampm == "am" and hours == 12:
        hours = 0
    return hours * 60 + mins


def room_type_from_number(room_num: int) -> str:
    last_digit = room_num % 10
    if last_digit in (1, 2):
        return "single"
    if last_digit in (3, 4):
        return "double"
    if last_digit == 5:
        return "family"
    return "single"


@dataclass
class RoomState:
    room: int
    floor: int
    room_type: str
    occupied_by: Optional[str] = None
    clean: bool = True
    cleaner_inside: bool = False
    dirty_since_min: Optional[int] = None
    cleaning_started_min: Optional[int] = None
    broken: bool = False
    repair_started_min: Optional[int] = None

    @property
    def size_rank(self) -> int:
        return ROOM_SIZE_RANK.get(self.room_type, 1)


@dataclass
class BookingState:
    booking_id: str
    guest: str = ""
    room_type: str = "single"
    children: int = 0
    step_free: bool = False
    nights: int = 1
    status: str = "booked"
    room: Optional[int] = None
    comment: str = ""
    arrival_time: Optional[str] = None
    checkout_due: Optional[str] = None
    arrived_at_min: Optional[int] = None
    last_event_id: str = ""
    is_fallback: bool = False

    @property
    def required_rank(self) -> int:
        return ROOM_SIZE_RANK.get(self.room_type, 1)

    @property
    def is_cancelled(self) -> bool:
        return self.status.lower() in ("cancelled", "canceled")

    @property
    def is_checked_out(self) -> bool:
        return self.status.lower() in ("checked_out", "checked-out", "departed", "left")

    @property
    def is_checked_in(self) -> bool:
        return self.status.lower() in ("checked_in", "checked-in", "staying", "occupied")

    @property
    def is_arrived(self) -> bool:
        return self.status.lower() in ("arrived", "waiting") or self.arrived_at_min is not None

    @property
    def is_active(self) -> bool:
        return not self.is_cancelled and not self.is_checked_out


@dataclass
class MessageItem:
    message_id: str
    booking_id: Optional[str]
    text: str
    received_at: str
    received_at_min: Optional[int]
    replied: bool = False


@dataclass
class RepairRequest:
    room: int
    reason: str
    requested_at_min: Optional[int]
    urgent: bool = False
    dispatched: bool = False
    completed: bool = False


@dataclass
class NoticeItem:
    event_id: str
    occurred_at: str
    text: str


class HotelState:
    """Authoritative live state combining /rooms, /bookings, and /events."""

    def __init__(self) -> None:
        self.hotel_time: str = "06:00"
        self.hotel_minutes: int = 360
        self.finished: bool = False
        self.last_event_cursor: str | int = 0
        self.seen_event_ids: Set[str] = set()

        self.rooms: Dict[int, RoomState] = {}
        self.bookings: Dict[str, BookingState] = {}
        self.messages: Dict[str, MessageItem] = {}
        self.repair_queue: List[RepairRequest] = []
        self.notices: List[NoticeItem] = []

        # Track active cleaning/repair jobs locally in addition to /rooms
        self.active_cleanings: Set[int] = set()
        self.active_repair_room: Optional[int] = None
        self.replied_message_ids: Set[str] = set()
        self.noisy_floors: Set[int] = set()
        self.blocked_rooms: Set[int] = set()  # e.g. from notice or severe damage
        self.blocked_until: Dict[int, int] = {}  # room -> hotel_minutes when block expires
        self.needs_bookings_sync: bool = False

    def update_time(self, hotel_time: Optional[str]) -> None:
        if hotel_time:
            self.hotel_time = hotel_time
            parsed = parse_hotel_minutes(hotel_time)
            if parsed is not None:
                self.hotel_minutes = parsed
                # Unblock any rooms whose temporary inspection window has expired
                expired = [rm for rm, until in self.blocked_until.items() if self.hotel_minutes >= until]
                for rm in expired:
                    self.blocked_until.pop(rm, None)
                    self.blocked_rooms.discard(rm)
                    logger.info("Auto-unblocked room %s (window expired at %s)", rm, hotel_time)

    def sync_rooms(self, payload: Dict[str, Any]) -> None:
        self.update_time(payload.get("hotel_time"))
        rooms_list = payload.get("rooms", [])
        for r in rooms_list:
            num = int(r["room"])
            floor = int(r.get("floor", num // 100))
            rtype = str(r.get("type", room_type_from_number(num))).lower()
            occupied_by = r.get("occupied_by")
            clean = bool(r.get("clean", True))
            cleaner_inside = bool(r.get("cleaner_inside", False))

            existing = self.rooms.get(num)
            if existing is None:
                dirty_since = None if clean else self.hotel_minutes
                self.rooms[num] = RoomState(
                    room=num,
                    floor=floor,
                    room_type=rtype,
                    occupied_by=occupied_by,
                    clean=clean,
                    cleaner_inside=cleaner_inside,
                    dirty_since_min=dirty_since,
                )
            else:
                was_clean = existing.clean
                existing.floor = floor
                existing.room_type = rtype
                existing.occupied_by = occupied_by
                existing.clean = clean
                existing.cleaner_inside = cleaner_inside

                if not clean and was_clean and existing.dirty_since_min is None:
                    existing.dirty_since_min = self.hotel_minutes
                if clean:
                    existing.dirty_since_min = None
                    existing.cleaning_started_min = None
                    self.active_cleanings.discard(num)

                if cleaner_inside:
                    self.active_cleanings.add(num)

                # If room is occupied, ensure booking reflects it
                if occupied_by and occupied_by in self.bookings:
                    b = self.bookings[occupied_by]
                    b.room = num
                    if not b.is_checked_out and not b.is_cancelled:
                        b.status = "checked_in"

    def sync_bookings(self, payload: Dict[str, Any]) -> None:
        """Merge periodic /bookings report without clobbering fresher event state."""
        self.update_time(payload.get("hotel_time"))
        for b in payload.get("bookings", []):
            bid = str(b["booking_id"])
            room_val = int(b["room"]) if b.get("room") is not None else None
            existing = self.bookings.get(bid)
            if existing is None:
                self.bookings[bid] = BookingState(
                    booking_id=bid,
                    guest=str(b.get("guest", "")),
                    room_type=str(b.get("room_type", "single")).lower(),
                    children=int(b.get("children", 0) or 0),
                    step_free=bool(b.get("step_free", False)),
                    nights=int(b.get("nights", 1) or 1),
                    status=str(b.get("status", "booked")),
                    room=room_val,
                    comment=str(b.get("comment") or ""),
                    arrival_time=b.get("arrival_time"),
                    checkout_due=b.get("checkout_due"),
                )
            else:
                # If this was a fallback record from guest.arrived, hydrate real metadata now!
                if existing.is_fallback:
                    if b.get("room_type"):
                        existing.room_type = str(b["room_type"]).lower()
                    if b.get("step_free") is not None:
                        existing.step_free = bool(b["step_free"])
                    if b.get("children") is not None:
                        existing.children = int(b["children"] or 0)
                    existing.is_fallback = False
                # Only update static/metadata fields; preserve real-time status/room if we updated via events
                if b.get("guest"):
                    existing.guest = str(b["guest"])
                if b.get("comment") is not None:
                    existing.comment = str(b.get("comment") or "")
                if b.get("arrival_time"):
                    existing.arrival_time = b["arrival_time"]
                if b.get("checkout_due"):
                    existing.checkout_due = b["checkout_due"]
                if existing.room is None and room_val is not None and existing.is_active:
                    existing.room = room_val

    def apply_events(self, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Process events from GET /events and return newly seen events."""
        self.update_time(payload.get("hotel_time"))
        events = payload.get("events", [])
        new_events: List[Dict[str, Any]] = []

        for ev in events:
            ev_id = str(ev.get("event_id", ""))
            if not ev_id or ev_id in self.seen_event_ids:
                continue
            self.seen_event_ids.add(ev_id)
            new_events.append(ev)

            ev_type = str(ev.get("type", ""))
            occurred_at = str(ev.get("occurred_at", self.hotel_time))
            occ_min = parse_hotel_minutes(occurred_at) or self.hotel_minutes
            data = ev.get("data") or {}

            self._handle_single_event(ev_id, ev_type, occurred_at, occ_min, data)

        if "next" in payload and payload["next"] is not None:
            self.last_event_cursor = payload["next"]

        return new_events

    def _handle_single_event(
        self,
        ev_id: str,
        ev_type: str,
        occurred_at: str,
        occ_min: int,
        data: Dict[str, Any],
    ) -> None:
        if ev_type == "booking.created":
            bid = str(data.get("booking_id", ""))
            if not bid:
                return
            room_val = int(data["room"]) if data.get("room") is not None else None
            self.bookings[bid] = BookingState(
                booking_id=bid,
                guest=str(data.get("guest", "")),
                room_type=str(data.get("room_type", "single")).lower(),
                children=int(data.get("children", 0) or 0),
                step_free=bool(data.get("step_free", False)),
                nights=int(data.get("nights", 1) or 1),
                status=str(data.get("status", "booked")),
                room=room_val,
                comment=str(data.get("comment") or ""),
                arrival_time=data.get("arrival_time"),
                checkout_due=data.get("checkout_due"),
                last_event_id=ev_id,
            )

        elif ev_type == "booking.changed":
            bid = str(data.get("booking_id", ""))
            b = self.bookings.get(bid)
            if not b:
                return
            changes = data.get("changes") if isinstance(data.get("changes"), dict) else data
            if "room_type" in changes and changes["room_type"]:
                b.room_type = str(changes["room_type"]).lower()
            if "children" in changes and changes["children"] is not None:
                b.children = int(changes["children"])
            if "step_free" in changes and changes["step_free"] is not None:
                b.step_free = bool(changes["step_free"])
            if "nights" in changes and changes["nights"] is not None:
                b.nights = int(changes["nights"])
            if "comment" in changes and changes["comment"] is not None:
                b.comment = str(changes["comment"])
            if "arrival_time" in changes:
                b.arrival_time = changes["arrival_time"]
            if "checkout_due" in changes:
                b.checkout_due = changes["checkout_due"]
            if "status" in changes and changes["status"]:
                b.status = str(changes["status"])
            b.last_event_id = ev_id

        elif ev_type == "booking.cancelled":
            bid = str(data.get("booking_id", ""))
            b = self.bookings.get(bid)
            if b:
                b.status = "cancelled"
                if b.room is not None:
                    r = self.rooms.get(b.room)
                    if r and r.occupied_by == bid:
                        r.occupied_by = None
                b.room = None
                b.last_event_id = ev_id

        elif ev_type == "guest.arrived":
            bid = str(data.get("booking_id", ""))
            if not bid:
                return
            b = self.bookings.get(bid)
            if b is None:
                # Booking wasn't in hourly /bookings yet; create a fallback so we NEVER miss an arrival
                b = BookingState(
                    booking_id=bid,
                    guest=str(data.get("guest", bid)),
                    room_type=str(data.get("room_type", "single")).lower(),
                    children=int(data.get("children", 0) or 0),
                    step_free=bool(data.get("step_free", False)),
                    status="arrived",
                    arrived_at_min=occ_min,
                    last_event_id=ev_id,
                    is_fallback=True,
                )
                self.bookings[bid] = b
                self.needs_bookings_sync = True
                logger.warning("guest.arrived for unknown booking %s; created fallback record!", bid)
            else:
                b.arrived_at_min = occ_min
                if not b.is_checked_in:
                    b.status = "arrived"
                b.last_event_id = ev_id

        elif ev_type == "guest.checked_out":
            bid = str(data.get("booking_id", ""))
            room_num = int(data["room"]) if data.get("room") is not None else None
            b = self.bookings.get(bid)
            if b:
                if room_num is None:
                    room_num = b.room
                b.status = "checked_out"
                b.last_event_id = ev_id
            if room_num is not None and room_num in self.rooms:
                r = self.rooms[room_num]
                r.occupied_by = None
                r.clean = False
                if r.dirty_since_min is None:
                    r.dirty_since_min = occ_min

        elif ev_type == "message.received":
            mid = str(data.get("message_id", ""))
            if not mid or mid in self.messages:
                return
            bid = str(data["booking_id"]) if data.get("booking_id") else None
            text = str(data.get("text", ""))
            self.messages[mid] = MessageItem(
                message_id=mid,
                booking_id=bid,
                text=text,
                received_at=occurred_at,
                received_at_min=occ_min,
                replied=mid in self.replied_message_ids,
            )

        elif ev_type == "cleaning.finished":
            if data.get("room") is not None:
                room_num = int(data["room"])
                self.active_cleanings.discard(room_num)
                r = self.rooms.get(room_num)
                if r:
                    r.clean = True
                    r.cleaner_inside = False
                    r.dirty_since_min = None
                    r.cleaning_started_min = None

        elif ev_type == "repair.finished":
            if data.get("room") is not None:
                room_num = int(data["room"])
                if self.active_repair_room == room_num:
                    self.active_repair_room = None
                r = self.rooms.get(room_num)
                if r:
                    r.broken = False
                    r.repair_started_min = None
                for req in self.repair_queue:
                    if req.room == room_num and req.dispatched and not req.completed:
                        req.completed = True

        elif ev_type == "notice":
            text = str(data.get("text", ""))
            self.notices.append(
                NoticeItem(event_id=ev_id, occurred_at=occurred_at, text=text)
            )
            # Auto-block rooms if notice says they must stay empty/closed/out of order
            lower = text.lower()
            if any(kw in lower for kw in ("must be empty", "stay empty", "empty and clean", "out of order", "closed", "do not use")):
                # Parse deadline + duration (e.g., "at 17:04 and stay that way for one hour")
                m_time = re.search(r"at\s+(\d{1,2}:\d{2})", lower)
                unblock_at: Optional[int] = None
                if m_time:
                    t_min = parse_hotel_minutes(m_time.group(1))
                    if t_min is not None:
                        dur = 60 if ("one hour" in lower or "1 hour" in lower) else (120 if ("two hour" in lower or "2 hour" in lower) else 60)
                        unblock_at = t_min + dur
                for rm_str in re.findall(r"\b([1-4]0[1-5])\b", text):
                    rm_num = int(rm_str)
                    self.blocked_rooms.add(rm_num)
                    if unblock_at is not None:
                        self.blocked_until[rm_num] = unblock_at
                    logger.warning("Auto-blocked room %s due to notice (until=%s)!", rm_num, unblock_at)
            logger.critical("\n" + "=" * 70 + f"\nNOTICE RECEIVED at {occurred_at}:\n{text}\n" + "=" * 70)

    def save_snapshot(self, path: str = "state_snapshot.json") -> None:
        data = {
            "hotel_time": self.hotel_time,
            "finished": self.finished,
            "last_event_cursor": self.last_event_cursor,
            "active_cleanings": sorted(self.active_cleanings),
            "active_repair_room": self.active_repair_room,
            "notices": [asdict(n) for n in self.notices],
            "rooms": {str(k): asdict(v) for k, v in sorted(self.rooms.items())},
            "bookings": {k: asdict(v) for k, v in self.bookings.items()},
            "pending_messages": [
                asdict(m) for m in self.messages.values() if not m.replied
            ],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
