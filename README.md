# Azzurro Hotel Automation

Autonomous Python controller for the Azzurro Hotels simulation API.

## Architecture
- `config.py` — Environment configuration, hotel layout constants, deadlines, and rate limits.
- `api_client.py` — Thread-safe rate-limited HTTP client (max 4 req/s) with automatic retries/backoff.
- `state.py` — Live state tracker merging `/rooms`, `/bookings`, and `/events` so decisions never rely on stale hourly booking reports alone.
- `brain.py` — Decision engine:
  - **Room assignment**: Enforces `step_free` (floor 1), room size (`single <= double <= family`), cleanliness, and guest comment preferences (floor, quietness, cot/upgrade, near another guest, specific room). Conservatively avoids wasting family rooms or floor-1 rooms when not needed, and never moves checked-in guests without a reason.
  - **Cleaning scheduler**: Dispatches up to 2 concurrent cleaners to dirty, unoccupied rooms, prioritizing rooms near the 4-hour deadline and rooms needed for upcoming arrivals.
  - **Messages & Repairs**: Classifies guest messages into the 8 allowed topics, enforces `escalate=true` strictly for `refund` or `safety`, never promises money back, and dispatches the repair person (1 at a time, safety-first) when something is broken. Supports optional OpenAI-compatible LLM enhancement via `LLM_API_KEY` with a deterministic fallback.
- `main.py` — Main polling loop with logging (`hotel_run.log`), live state snapshots (`state_snapshot.json`), and loud alerts on `notice` events.
- `manual_ctl.py` — CLI for manual inspection and API overrides during a live run.

## Setup & Run
1. Copy `.env.example` to `.env` and set `HOTEL_API_KEY`.
2. Install dependencies:
   ```bash
   pip install requests python-dotenv
   ```
3. Start a practice day or final run in the browser, then run:
   ```bash
   python main.py
   ```
4. Manual inspection / override anytime in another terminal:
   ```bash
   python manual_ctl.py rooms
   python manual_ctl.py assign <booking_id> <room>
   ```
