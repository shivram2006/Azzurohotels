import os
from dotenv import load_dotenv

load_dotenv()

HOTEL_API_BASE = os.getenv(
    "HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1"
).rstrip("/")
HOTEL_API_KEY = os.getenv("HOTEL_API_KEY", "")

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")

# Hotel layout constants
FLOORS = (1, 2, 3, 4)
ROOMS_PER_FLOOR = (1, 2, 3, 4, 5)
ROOM_SIZE_RANK = {
    "single": 1,
    "double": 2,
    "family": 3,
}

# Operational limits & deadlines (in hotel minutes)
MAX_CLEANERS = 2
CLEANING_DURATION_MIN = 30
CLEANING_DEADLINE_MIN = 240  # 4 hours

MAX_REPAIR_STAFF = 1
REPAIR_DURATION_MIN = 45
REPAIR_DEADLINE_MIN = 120  # 2 hours

MESSAGE_DEADLINE_MIN = 120  # 2 hours
SAFETY_MESSAGE_DEADLINE_MIN = 30  # 30 minutes

# API rate limit: 5 req/s max -> keep safely at 4 req/s (0.25s min interval)
MIN_REQUEST_INTERVAL_SEC = 0.25
POLL_INTERVAL_SEC = 2.0
ROOMS_SYNC_INTERVAL_SEC = 4.0
BOOKINGS_SYNC_INTERVAL_SEC = 20.0

ALLOWED_TOPICS = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)
