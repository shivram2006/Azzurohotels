import argparse
import json
from api_client import HotelAPIClient


def main() -> None:
    parser = argparse.ArgumentParser(description="Manual control CLI for Azzurro Hotel API")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("rooms")
    sub.add_parser("bookings")

    p_ev = sub.add_parser("events")
    p_ev.add_argument("after", nargs="?", default="0")

    p_assign = sub.add_parser("assign")
    p_assign.add_argument("booking_id")
    p_assign.add_argument("room", type=int)

    p_clean = sub.add_parser("clean")
    p_clean.add_argument("room", type=int)

    p_repair = sub.add_parser("repair")
    p_repair.add_argument("room", type=int)

    p_reply = sub.add_parser("reply")
    p_reply.add_argument("message_id")
    p_reply.add_argument("text")
    p_reply.add_argument("--topics", nargs="+", required=True)
    p_reply.add_argument("--escalate", action="store_true")

    args = parser.parse_args()
    api = HotelAPIClient()

    if args.cmd == "status":
        res = api.get_status()
    elif args.cmd == "rooms":
        res = api.get_rooms()
    elif args.cmd == "bookings":
        res = api.get_bookings()
    elif args.cmd == "events":
        res = api.get_events(after=args.after)
    elif args.cmd == "assign":
        res = api.assign_room(args.booking_id, args.room)
    elif args.cmd == "clean":
        res = api.clean_room(args.room)
    elif args.cmd == "repair":
        res = api.repair_room(args.room)
    elif args.cmd == "reply":
        res = api.reply_message(args.message_id, args.text, args.topics, args.escalate)
    else:
        raise SystemExit(1)

    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
