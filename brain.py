from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

from api_client import HotelAPIClient, HotelAPIError
from config import (
    ALLOWED_TOPICS,
    CLEANING_DEADLINE_MIN,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    MAX_CLEANERS,
    MAX_REPAIR_STAFF,
)
from state import (
    BookingState,
    HotelState,
    MessageItem,
    RepairRequest,
    RoomState,
    parse_hotel_minutes,
)

logger = logging.getLogger("hotel.brain")


@dataclass
class RoomPreferences:
    preferred_room: Optional[int] = None
    required_floor: Optional[int] = None
    strict_floor_1: bool = False
    preferred_floor: Optional[int] = None
    min_floor: Optional[int] = None
    max_floor: Optional[int] = None
    prefer_high_floor: bool = False
    prefer_low_floor: bool = False
    prefer_quiet: bool = False
    prefer_bigger: bool = False
    near_guest_name: Optional[str] = None


def parse_comment_preferences(comment: str) -> RoomPreferences:
    """Extract room assignment constraints & preferences from a booking comment."""
    prefs = RoomPreferences()
    if not comment:
        return prefs
    c = comment.lower()

    # Specific room number (e.g. "room 304", "#205")
    m_room = re.search(r"(?:room|rm|#)\s*([1-4]0[1-5])\b", c)
    if m_room:
        prefs.preferred_room = int(m_room.group(1))

    # Step-free / ground floor / mobility constraints
    if any(
        kw in c
        for kw in (
            "ground floor",
            "ground level",
            "first floor",
            "1st floor",
            "floor 1",
            "no stairs",
            "cannot use stairs",
            "can't use stairs",
            "unable to use stairs",
            "avoid stairs",
            "without stairs",
            "wheelchair",
            "walker",
            "step free",
            "step-free",
            "mobility",
            "crutches",
            "broken leg",
            "knee",
            "stroller",
            "pram",
            "difficulty with stairs",
            "can't climb",
            "cannot climb",
        )
    ):
        prefs.required_floor = 1
        prefs.strict_floor_1 = True

    # Explicit floor preferences & min/max floor constraints
    if any(kw in c for kw in ("floor 3 or higher", "3rd floor or higher", "third floor or higher", "above floor 2", "above the second floor")):
        if "nothing above" not in c and "not above" not in c and "no higher" not in c:
            prefs.min_floor = 3
    if any(
        kw in c
        for kw in (
            "nothing above the second floor",
            "nothing above 2nd floor",
            "nothing above floor 2",
            "not above the second floor",
            "not above floor 2",
            "second floor or lower",
            "2nd floor or lower",
            "scared of heights",
            "fear of heights",
            "afraid of heights",
            "heights",
        )
    ):
        prefs.max_floor = 2
        prefs.prefer_low_floor = True

    if any(kw in c for kw in ("floor 2", "2nd floor", "second floor")) and prefs.max_floor is None:
        prefs.preferred_floor = 2
    elif any(kw in c for kw in ("floor 3", "3rd floor", "third floor")) and prefs.min_floor is None:
        prefs.preferred_floor = 3
    elif any(kw in c for kw in ("floor 4", "4th floor", "fourth floor", "top floor")):
        prefs.preferred_floor = 4

    if any(kw in c for kw in ("high floor", "upper floor", "nice view", "good view")):
        prefs.prefer_high_floor = True
    if any(kw in c for kw in ("low floor", "lower floor")):
        prefs.prefer_low_floor = True

    if any(
        kw in c
        for kw in (
            "quiet",
            "peaceful",
            "light sleeper",
            "away from noise",
            "not noisy",
            "baby",
            "infant",
            "studying",
            "work call",
        )
    ):
        prefs.prefer_quiet = True

    if any(
        kw in c
        for kw in (
            "cot",
            "crib",
            "extra bed",
            "spacious",
            "bigger room",
            "larger room",
            "bigger bed",
            "larger bed",
            "double bed",
            "two beds",
            "sister is joining",
            "friend is joining",
            "partner is joining",
            "partner got the days off",
            "booked for one",
            "two of us",
            "2 of us",
            "extra person",
            "two people",
            "2 people",
            "upgrade",
            "dog",
            "pet",
        )
    ):
        prefs.prefer_bigger = True

    # Near / same floor as another guest
    m_near = re.search(
        r"(?:near|next to|close to|same floor as|with)\s+([a-z]+(?:\s+[a-z]+)?)",
        c,
    )
    if m_near:
        candidate = m_near.group(1).strip()
        if candidate not in ("elevator", "lift", "stairs", "entrance", "reception", "exit"):
            prefs.near_guest_name = candidate

    return prefs


def is_room_suitable(
    room: RoomState,
    booking: BookingState,
    prefs: RoomPreferences,
    reserved_rooms: Set[int],
) -> bool:
    if room.room in reserved_rooms:
        return False
    if room.occupied_by is not None and room.occupied_by != booking.booking_id:
        return False
    if not room.clean or room.cleaner_inside:
        return False
    if room.broken:
        return False
    if room.size_rank < booking.required_rank:
        return False
    if booking.step_free and room.floor != 1:
        return False
    if prefs.required_floor is not None and room.floor != prefs.required_floor:
        return False
    if prefs.min_floor is not None and room.floor < prefs.min_floor:
        return False
    if prefs.max_floor is not None and room.floor > prefs.max_floor:
        return False
    return True


def score_room(
    room: RoomState,
    booking: BookingState,
    prefs: RoomPreferences,
    state: HotelState,
) -> float:
    score = 0.0

    # Exact room request
    if prefs.preferred_room is not None and room.room == prefs.preferred_room:
        score += 500.0

    # Floor preferences
    if prefs.preferred_floor is not None:
        score += 100.0 if room.floor == prefs.preferred_floor else -20.0 * abs(room.floor - prefs.preferred_floor)

    if prefs.prefer_high_floor:
        score += room.floor * 20.0
    if prefs.prefer_low_floor:
        score += (5 - room.floor) * 20.0

    # Quiet preference
    if prefs.prefer_quiet:
        if room.floor in state.noisy_floors:
            score -= 100.0
        score += room.floor * 8.0
        # End rooms (x01, x05) are typically quieter
        if room.room % 10 in (1, 5):
            score += 10.0

    # Near another guest
    if prefs.near_guest_name:
        for other in state.bookings.values():
            if (
                other.booking_id != booking.booking_id
                and other.is_active
                and other.room is not None
                and prefs.near_guest_name in other.guest.lower()
            ):
                other_floor = other.room // 100
                if room.floor == other_floor:
                    score += 150.0
                    score -= abs(room.room - other.room) * 5.0
                break

    # Fallback arrived guest with unknown booking metadata:
    # Keep floor 1 free for step_free/wheelchair guests (-80 on floor 1),
    # prefer floor 3/4 doubles (helps "floor 3 or higher" comments) over family/single.
    if booking.is_fallback:
        if room.floor == 1:
            score -= 80.0
        elif room.floor >= 3:
            score += 40.0
        if room.room_type == "double":
            score += 300.0
        elif room.room_type == "family":
            score += 260.0
        else:
            score += 0.0
        return score

    # Size conservation: prefer exact size unless bigger room/bed requested
    size_diff = room.size_rank - booking.required_rank
    if prefs.prefer_bigger:
        # Prefer +1 upgrade (e.g. single -> double) over +2 (single -> family) to conserve family rooms
        if size_diff == 1:
            score += 220.0
        elif size_diff >= 2:
            score += 150.0
        else:
            score -= 100.0
    else:
        score -= size_diff * 30.0

    # Save floor 1 rooms for step_free guests if booking doesn't need floor 1
    if not booking.step_free and prefs.required_floor != 1 and prefs.preferred_floor != 1 and not prefs.prefer_low_floor and prefs.max_floor != 1:
        if room.floor == 1:
            score -= 80.0

    return score


def _load_external_blocked_rooms() -> Set[int]:
    try:
        with open("blocked_rooms.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return {int(x) for x in data}
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.warning("Could not read blocked_rooms.json: %s", exc)
    return set()


def assign_rooms(state: HotelState, api: HotelAPIClient) -> None:
    """Assign suitable clean rooms to arrived and upcoming guests."""
    # Track rooms already occupied or pre-assigned to active bookings
    reserved_rooms: Set[int] = set(state.blocked_rooms) | _load_external_blocked_rooms()
    for r in state.rooms.values():
        if r.occupied_by is not None:
            reserved_rooms.add(r.room)

    for b in state.bookings.values():
        if b.is_active and b.room is not None:
            # Verify their pre-assigned room is still valid if not yet checked in
            r = state.rooms.get(b.room)
            if b.is_checked_in:
                reserved_rooms.add(b.room)
            elif r and r.clean and not r.cleaner_inside and not r.broken and (r.occupied_by in (None, b.booking_id)):
                reserved_rooms.add(b.room)
            else:
                # Pre-assigned room became dirty/occupied/broken before check-in -> release it
                logger.info(
                    "Releasing pre-assigned room %s for %s (%s) because it is no longer ready",
                    b.room,
                    b.guest,
                    b.booking_id,
                )
                b.room = None

    # Also move any checked-in guest whose current room became blocked (e.g. inspection notice!)
    blocked_set = set(state.blocked_rooms) | _load_external_blocked_rooms()
    for b in list(state.bookings.values()):
        if b.is_active and b.is_checked_in and b.room is not None and b.room in blocked_set:
            prefs = parse_comment_preferences(b.comment)
            candidates = [
                r for r in state.rooms.values() if is_room_suitable(r, b, prefs, reserved_rooms)
            ]
            if not candidates and not b.step_free:
                candidates = [
                    r for r in state.rooms.values() if is_room_suitable(r, b, RoomPreferences(), reserved_rooms)
                ]
            if candidates:
                best_room = max(candidates, key=lambda r: score_room(r, b, prefs, state))
                try:
                    api.assign_room(b.booking_id, best_room.room)
                    old_room = b.room
                    if old_room in state.rooms and state.rooms[old_room].occupied_by == b.booking_id:
                        state.rooms[old_room].occupied_by = None
                        state.rooms[old_room].clean = False
                        state.rooms[old_room].dirty_since_min = state.hotel_minutes
                    b.room = best_room.room
                    reserved_rooms.add(best_room.room)
                    logger.warning(
                        "Moved %s (%s) from blocked room %s -> %s",
                        b.guest,
                        b.booking_id,
                        old_room,
                        best_room.room,
                    )
                except HotelAPIError as exc:
                    logger.error("Failed to move %s from blocked room %s: %s", b.booking_id, b.room, exc)

    # Sort active unassigned bookings: arrived guests FIRST, then by arrival time
    unassigned: List[BookingState] = [
        b
        for b in state.bookings.values()
        if b.is_active and not b.is_checked_in and b.room is None
    ]

    def booking_priority(b: BookingState) -> Tuple[int, int, int]:
        arrived_prio = 0 if b.is_arrived else 1
        arr_min = parse_hotel_minutes(b.arrival_time)
        if arr_min is None:
            arr_min = 9999
        # Step-free and family rooms have fewer options -> assign earlier
        scarcity = 0 if b.step_free else (1 if b.required_rank == 3 else 2)
        return (arrived_prio, arr_min, scarcity)

    unassigned.sort(key=booking_priority)

    for b in unassigned:
        arr_min = parse_hotel_minutes(b.arrival_time)
        # For not-yet-arrived guests, pre-assign within 30 hotel minutes of arrival (or if no arrival_time)
        if not b.is_arrived and arr_min is not None and (arr_min - state.hotel_minutes) > 30:
            continue

        prefs = parse_comment_preferences(b.comment)
        candidates = [
            r
            for r in state.rooms.values()
            if is_room_suitable(r, b, prefs, reserved_rooms)
        ]

        # Only relax soft floor preference if the guest has ALREADY arrived, is NOT step_free / wheelchair / no-stairs, and no strict match exists
        if not candidates and b.is_arrived and not b.step_free and not prefs.strict_floor_1 and (prefs.required_floor is not None or prefs.min_floor is not None or prefs.max_floor is not None):
            relaxed = RoomPreferences(
                preferred_room=prefs.preferred_room,
                preferred_floor=prefs.required_floor,
                prefer_high_floor=prefs.prefer_high_floor,
                prefer_low_floor=prefs.prefer_low_floor or (prefs.max_floor is not None),
                prefer_quiet=prefs.prefer_quiet,
                prefer_bigger=prefs.prefer_bigger,
                near_guest_name=prefs.near_guest_name,
            )
            candidates = [
                r
                for r in state.rooms.values()
                if is_room_suitable(r, b, relaxed, reserved_rooms)
            ]

        if not candidates:
            if b.is_arrived:
                logger.warning(
                    "URGENT: Arrived guest %s (%s, type=%s, step_free=%s) has NO clean suitable room right now!",
                    b.guest,
                    b.booking_id,
                    b.room_type,
                    b.step_free,
                )
            continue

        best_room = max(candidates, key=lambda r: score_room(r, b, prefs, state))
        try:
            api.assign_room(b.booking_id, best_room.room)
            b.room = best_room.room
            reserved_rooms.add(best_room.room)
            logger.info(
                "Assigned room %s (%s) to %s (%s) [arrived=%s, step_free=%s, comment=%r]",
                best_room.room,
                best_room.room_type,
                b.guest,
                b.booking_id,
                b.is_arrived,
                b.step_free,
                b.comment,
            )
        except HotelAPIError as exc:
            logger.error("Failed to assign room %s to %s: %s", best_room.room, b.booking_id, exc)


def schedule_cleaning(state: HotelState, api: HotelAPIClient) -> None:
    """Dispatch up to MAX_CLEANERS (2) cleaners to dirty, unoccupied rooms."""
    busy = sum(
        1 for r in state.rooms.values() if r.cleaner_inside or r.room in state.active_cleanings
    )
    slots = MAX_CLEANERS - busy
    if slots <= 0:
        return

    # Check what types/floors of rooms are needed soon by unassigned bookings
    need_floor1 = any(
        b.is_active and not b.is_checked_in and b.room is None and b.step_free
        for b in state.bookings.values()
    )
    need_family = any(
        b.is_active and not b.is_checked_in and b.room is None and b.required_rank == 3
        for b in state.bookings.values()
    )
    need_double = any(
        b.is_active and not b.is_checked_in and b.room is None and b.required_rank == 2
        for b in state.bookings.values()
    )

    dirty_rooms = [
        r
        for r in state.rooms.values()
        if not r.clean
        and not r.cleaner_inside
        and r.occupied_by is None
        and r.room not in state.active_cleanings
    ]
    if not dirty_rooms:
        return

    def clean_priority(r: RoomState) -> Tuple[float, int]:
        dirty_age = (
            state.hotel_minutes - r.dirty_since_min
            if r.dirty_since_min is not None
            else 0
        )
        score = float(dirty_age)
        # Boost if approaching 4-hour (240 min) deadline
        if dirty_age >= CLEANING_DEADLINE_MIN - 60:
            score += 500.0
        # Boost if needed for waiting/upcoming guests
        if need_floor1 and r.floor == 1:
            score += 200.0
        if need_family and r.size_rank == 3:
            score += 180.0
        if need_double and r.size_rank == 2:
            score += 120.0
        return (score, -r.room)

    dirty_rooms.sort(key=clean_priority, reverse=True)

    for r in dirty_rooms[:slots]:
        try:
            api.clean_room(r.room)
            r.cleaner_inside = True
            r.cleaning_started_min = state.hotel_minutes
            state.active_cleanings.add(r.room)
            logger.info("Sent cleaner to room %s (dirty_since=%s)", r.room, r.dirty_since_min)
        except HotelAPIError as exc:
            if exc.status_code == 409:
                r.cleaner_inside = True
                state.active_cleanings.add(r.room)
                logger.info("Room %s already has a cleaner inside (409); tracking it.", r.room)
            else:
                logger.error("Failed to send cleaner to room %s: %s", r.room, exc)


def _classify_message_deterministic(
    msg: MessageItem, booking: Optional[BookingState]
) -> Tuple[List[str], bool, bool, Optional[int], str]:
    """
    Returns (topics, escalate, needs_repair, repair_room, reply_text).
    """
    t = msg.text.lower()
    topics: List[str] = []

    is_safety = any(
        kw in t
        for kw in (
            "fire",
            "smoke",
            "burning",
            "burnt",
            "power socket",
            "socket",
            "outlet",
            "plug",
            "short circuit",
            "gas",
            "spark",
            "sparks",
            "electric",
            "shock",
            "exposed wire",
            "wires",
            "blood",
            "hurt",
            "injured",
            "injury",
            "fell",
            "slip",
            "broken glass",
            "won't lock",
            "wont lock",
            "cannot lock",
            "can't lock",
            "lock is broken",
            "door won't close",
            "unsafe",
            "danger",
            "hazard",
            "emergency",
            "carbon monoxide",
            "alarm",
            "trapped",
            "stuck in",
            "ambulance",
            "medical",
            "peligro",
            "humo",
            "fuego",
            "quemado",
        )
    )
    if is_safety:
        topics.append("safety")

    is_refund = any(
        kw in t
        for kw in (
            "refund",
            "money back",
            "reimburse",
            "compensation",
            "compensate",
            "overcharged",
            "discount",
            "waive",
            "credit back",
            "pay me back",
            "reembolso",
            "devolver el dinero",
        )
    )
    if is_refund:
        topics.append("refund")

    is_broken = any(
        kw in t
        for kw in (
            "broken",
            "not working",
            "doesn't work",
            "doesnt work",
            "won't work",
            "wont work",
            "stopped working",
            "no funciona",
            "arreglarla",
            "arreglarlo",
            "reparar",
            "fuga",
            "agua caliente",
            "calefaccion",
            "burning",
            "power socket",
            "socket",
            "outlet",
            "plug",
            "leak",
            "leaking",
            "dripping",
            "clogged",
            "blocked",
            "flood",
            "no hot water",
            "no water",
            "poca agua",
            "sin agua",
            "freezing",
            "no heat",
            "heating",
            "ac ",
            "a/c",
            "air con",
            "air conditioning",
            "aire acondicionado",
            "calefacción",
            "toilet",
            "shower",
            "sink",
            "faucet",
            "tap ",
            "light",
            "lamp",
            "tv",
            "television",
            "window",
            "handle",
            "lock",
            "door won't",
            "door is broken",
            "broken door",
            "door handle",
            "radiator",
            "fridge",
            "kettle",
            "hairdryer",
        )
    )
    is_room_problem = is_broken or any(
        kw in t
        for kw in (
            "dirty",
            "stain",
            "smell",
            "odor",
            "odour",
            "towel",
            "sheet",
            "pillow",
            "soap",
            "toilet paper",
            "wifi",
            "wi-fi",
            "internet",
            "cold room",
            "hot room",
            "ants",
            "bugs",
            "cockroach",
        )
    )
    if is_room_problem:
        topics.append("room_problem")

    is_noise = any(
        kw in t
        for kw in (
            "noise",
            "noisy",
            "loud",
            "party",
            "music",
            "banging",
            "shouting",
            "barking",
            "construction",
            "drilling",
            "can't sleep",
            "cannot sleep",
        )
    )
    if is_noise:
        topics.append("noise")

    is_late = any(
        kw in t
        for kw in (
            "late",
            "delayed",
            "flight",
            "traffic",
            "running behind",
            "arrive after",
            "arriving at",
            "midnight",
            "tonight",
        )
    )
    if is_late:
        topics.append("late_arrival")

    is_early = any(
        kw in t
        for kw in (
            "early",
            "sooner",
            "already here",
            "arrived early",
            "check in early",
            "checkin early",
            "drop bags",
            "luggage",
        )
    )
    if is_early:
        topics.append("early_checkin")

    is_lost = any(
        kw in t
        for kw in (
            "lost",
            "left behind",
            "forgot",
            "forgotten",
            "missing",
            "charger",
            "passport",
            "wallet",
            "bag",
            "jacket",
            "glasses",
            "watch",
            "phone",
        )
    )
    if is_lost:
        topics.append("lost_property")

    if "?" in t or any(
        kw in t
        for kw in (
            "what time",
            "where is",
            "how do",
            "is there",
            "do you",
            "can i",
            "could i",
            "breakfast",
            "parking",
            "check out",
            "checkout",
            "password",
            "directions",
        )
    ):
        topics.append("question")

    if not topics:
        topics.append("question")

    # Deduplicate preserving order & validate against ALLOWED_TOPICS
    topics = [tp for tp in dict.fromkeys(topics) if tp in ALLOWED_TOPICS]
    escalate = ("refund" in topics) or ("safety" in topics)

    # Determine repair room
    repair_room: Optional[int] = None
    m_room = re.search(r"\b([1-4]0[1-5])\b", t)
    if m_room:
        repair_room = int(m_room.group(1))
    elif booking and booking.room is not None:
        repair_room = booking.room

    needs_repair = is_broken and (repair_room is not None)

    # Build polite, accurate reply (NEVER promise a refund!)
    guest_name = booking.guest.split()[0] if (booking and booking.guest) else "Guest"
    parts: List[str] = [f"Hello {guest_name}, thank you for contacting us."]

    if is_safety:
        parts.append(
            "Your safety is our top priority. We have immediately escalated this to our manager and urgent response team."
        )
    if needs_repair:
        parts.append(
            f"We have dispatched our maintenance technician to inspect and repair room {repair_room} as soon as possible."
        )
    elif is_room_problem:
        parts.append(
            "We apologize for the inconvenience with your room and are looking into this right away."
        )
    if is_noise:
        parts.append(
            "We are sorry about the noise disturbance and will address it promptly so you can rest comfortably."
        )
    if is_late:
        parts.append(
            "Thank you for letting us know about your late arrival—we have noted this on your booking."
        )
    if is_early:
        parts.append(
            "We have noted your early check-in request and will do our best to have a suitable room ready as soon as possible."
        )
    if is_lost:
        parts.append(
            "We have logged your lost property inquiry with our housekeeping and front desk team and will check right away."
        )
    if is_refund:
        parts.append(
            "I have escalated your request regarding a refund to our hotel manager, who will review it and follow up with you directly."
        )
    if "question" in topics and len(parts) == 1:
        parts.append(
            "Our front desk team has received your question and is happy to help—please let us know if you need any further details."
        )

    reply_text = " ".join(parts)
    return topics, escalate, needs_repair, repair_room, reply_text


def _classify_message_llm(
    msg: MessageItem, booking: Optional[BookingState]
) -> Optional[Tuple[List[str], bool, bool, Optional[int], str]]:
    """Optional AI-powered message classification & reply via OpenAI-compatible API."""
    if not LLM_API_KEY:
        return None

    guest_info = (
        f"Guest: {booking.guest}, Room: {booking.room}, Status: {booking.status}, Comment: {booking.comment}"
        if booking
        else "No booking details available."
    )
    prompt = (
        "You are an AI hotel front-desk assistant. Classify the guest message and write a concise, polite reply.\n"
        f"Allowed topics: {', '.join(ALLOWED_TOPICS)}\n"
        "Rules:\n"
        "1. Set escalate=true ONLY if the guest wants money back (refund) OR someone could get hurt (safety).\n"
        "2. NEVER promise a refund or money back; say a manager will review it.\n"
        "3. Set needs_repair=true if something physical in the room is broken/leaking/clogged/not working.\n"
        "4. Return strict JSON with keys: topics (list of strings), escalate (bool), needs_repair (bool), "
        "repair_room (int or null), reply_text (string).\n\n"
        f"Booking info: {guest_info}\n"
        f"Message: {msg.text}"
    )

    try:
        resp = requests.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {LLM_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": LLM_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            },
            timeout=10,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)

        topics = [t for t in parsed.get("topics", []) if t in ALLOWED_TOPICS]
        if not topics:
            topics = ["question"]
        # Enforce hard escalation rule regardless of LLM output
        escalate = ("refund" in topics) or ("safety" in topics)
        needs_repair = bool(parsed.get("needs_repair", False))
        repair_room = parsed.get("repair_room")
        if repair_room is not None:
            repair_room = int(repair_room)
        elif booking and booking.room is not None:
            repair_room = booking.room
        reply_text = str(parsed.get("reply_text", "")).strip()
        if not reply_text:
            return None
        return topics, escalate, needs_repair, repair_room, reply_text
    except Exception as exc:
        logger.warning("LLM classification failed, falling back to deterministic engine: %s", exc)
        return None


def process_messages_and_repairs(state: HotelState, api: HotelAPIClient) -> None:
    """Reply to all pending guest messages and dispatch repairs (1 repair person)."""
    pending = [m for m in state.messages.values() if not m.replied]
    # Prioritize safety/urgent messages first
    pending.sort(key=lambda m: m.received_at_min or 0)

    for msg in pending:
        booking = state.bookings.get(msg.booking_id) if msg.booking_id else None

        result = _classify_message_llm(msg, booking)
        if result is None:
            result = _classify_message_deterministic(msg, booking)

        topics, escalate, needs_repair, repair_room, reply_text = result

        # Track noisy floor if noise reported
        if "noise" in topics and booking and booking.room is not None:
            state.noisy_floors.add(booking.room // 100)

        # Queue repair if needed
        if needs_repair and repair_room is not None and repair_room in state.rooms:
            already_queued = any(
                req.room == repair_room and not req.completed for req in state.repair_queue
            )
            if not already_queued:
                state.repair_queue.append(
                    RepairRequest(
                        room=repair_room,
                        reason=msg.text[:120],
                        requested_at_min=msg.received_at_min or state.hotel_minutes,
                        urgent=("safety" in topics),
                    )
                )
                state.rooms[repair_room].broken = True
                logger.info("Queued repair for room %s (urgent=%s)", repair_room, "safety" in topics)

        try:
            api.reply_message(
                message_id=msg.message_id,
                text=reply_text,
                topics=topics,
                escalate=escalate,
            )
            msg.replied = True
            state.replied_message_ids.add(msg.message_id)
            logger.info(
                "Replied to msg %s (booking=%s, topics=%s, escalate=%s)",
                msg.message_id,
                msg.booking_id,
                topics,
                escalate,
            )
        except HotelAPIError as exc:
            if exc.status_code in (400, 409):
                # Already replied or invalid message_id
                msg.replied = True
                state.replied_message_ids.add(msg.message_id)
                logger.warning("Skipping msg %s (%s)", msg.message_id, exc)
            else:
                logger.error("Failed to reply to msg %s: %s", msg.message_id, exc)

    # Dispatch repair person if free (1 repair person, 45 min/job)
    if state.active_repair_room is None:
        pending_repairs = [
            req for req in state.repair_queue if not req.dispatched and not req.completed
        ]
        if pending_repairs:
            pending_repairs.sort(
                key=lambda req: (0 if req.urgent else 1, req.requested_at_min or 0)
            )
            next_req = pending_repairs[0]
            try:
                api.repair_room(next_req.room)
                next_req.dispatched = True
                state.active_repair_room = next_req.room
                if next_req.room in state.rooms:
                    state.rooms[next_req.room].repair_started_min = state.hotel_minutes
                logger.info(
                    "Dispatched repair person to room %s (%s)",
                    next_req.room,
                    next_req.reason,
                )
            except HotelAPIError as exc:
                logger.error("Failed to dispatch repair to room %s: %s", next_req.room, exc)
