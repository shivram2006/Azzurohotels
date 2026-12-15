import unittest
from unittest.mock import MagicMock

from brain import (
    _classify_message_deterministic,
    assign_rooms,
    parse_comment_preferences,
    process_messages_and_repairs,
    schedule_cleaning,
)
from state import BookingState, HotelState, MessageItem


class TestHotelAutomation(unittest.TestCase):
    def _make_state(self) -> HotelState:
        state = HotelState()
        rooms = []
        for floor in (1, 2, 3, 4):
            for num in (1, 2, 3, 4, 5):
                r_num = floor * 100 + num
                rtype = "single" if num in (1, 2) else ("double" if num in (3, 4) else "family")
                rooms.append(
                    {
                        "room": r_num,
                        "floor": floor,
                        "type": rtype,
                        "occupied_by": None,
                        "clean": True,
                        "cleaner_inside": False,
                    }
                )
        state.sync_rooms({"hotel_time": "10:00", "rooms": rooms})
        return state

    def test_step_free_and_upgrade(self):
        state = self._make_state()
        api = MagicMock()
        # Make 101 and 102 dirty, so step_free single guest must upgrade to 103 or 104 on floor 1
        state.rooms[101].clean = False
        state.rooms[102].clean = False

        state.bookings["b1"] = BookingState(
            booking_id="b1",
            guest="Alice Smith",
            room_type="single",
            step_free=True,
            status="arrived",
            arrived_at_min=600,
        )
        assign_rooms(state, api)
        api.assign_room.assert_called_once()
        _, assigned_room = api.assign_room.call_args[0]
        self.assertEqual(assigned_room // 100, 1)
        self.assertIn(assigned_room, (103, 104, 105))

    def test_comment_preferences(self):
        prefs = parse_comment_preferences("Need a quiet top floor room, preferably room 405")
        self.assertEqual(prefs.preferred_room, 405)
        self.assertEqual(prefs.preferred_floor, 4)
        self.assertTrue(prefs.prefer_quiet)

    def test_cleaning_limit_and_priority(self):
        state = self._make_state()
        api = MagicMock()
        state.rooms[101].clean = False
        state.rooms[101].dirty_since_min = 400  # 200 min dirty
        state.rooms[202].clean = False
        state.rooms[202].dirty_since_min = 580  # 20 min dirty
        state.rooms[303].clean = False
        state.rooms[303].dirty_since_min = 590  # 10 min dirty

        schedule_cleaning(state, api)
        # Only 2 cleaners available
        self.assertEqual(api.clean_room.call_count, 2)
        cleaned = [call.args[0] for call in api.clean_room.call_args_list]
        self.assertIn(101, cleaned)
        self.assertIn(202, cleaned)

    def test_message_escalation_and_repair(self):
        state = self._make_state()
        api = MagicMock()
        state.bookings["b2"] = BookingState(
            booking_id="b2",
            guest="Bob Jones",
            room_type="double",
            status="checked_in",
            room=203,
        )
        state.messages["m1"] = MessageItem(
            message_id="m1",
            booking_id="b2",
            text="The shower is leaking and there is water everywhere! I want a refund.",
            received_at="10:05",
            received_at_min=605,
        )
        process_messages_and_repairs(state, api)
        api.reply_message.assert_called_once()
        kwargs = api.reply_message.call_args.kwargs
        self.assertTrue(kwargs["escalate"])
        self.assertIn("refund", kwargs["topics"])
        self.assertIn("room_problem", kwargs["topics"])
        self.assertNotIn("we will refund", kwargs["text"].lower())
        api.repair_room.assert_called_once_with(203)

    def test_non_escalation_question(self):
        msg = MessageItem(
            message_id="m2",
            booking_id=None,
            text="What time is breakfast served?",
            received_at="10:10",
            received_at_min=610,
        )
        topics, escalate, needs_repair, _, _ = _classify_message_deterministic(msg, None)
        self.assertFalse(escalate)
        self.assertFalse(needs_repair)
        self.assertEqual(topics, ["question"])

    def test_unknown_guest_arrived_fallback(self):
        state = self._make_state()
        api = MagicMock()
        state.apply_events(
            {
                "hotel_time": "15:20",
                "events": [
                    {
                        "event_id": "E99",
                        "type": "guest.arrived",
                        "occurred_at": "15:20",
                        "data": {"booking_id": "B9999"},
                    }
                ],
            }
        )
        assign_rooms(state, api)
        api.assign_room.assert_called_once()
        _, assigned_room = api.assign_room.call_args[0]
        # Prefers floor 3/4 double (303/304/403/404) while keeping floor 1 free for step_free
        self.assertIn(assigned_room, (303, 304, 403, 404))

    def test_scared_of_heights_max_floor_2(self):
        state = self._make_state()
        api = MagicMock()
        # Make floor 1 and floor 2 singles dirty, leave 203 (double) and 301 (single) clean
        state.rooms[101].clean = False
        state.rooms[102].clean = False
        state.rooms[201].clean = False
        state.rooms[202].clean = False
        state.bookings["B200"] = BookingState(
            booking_id="B200",
            guest="Ben Murphy",
            room_type="single",
            status="expected",
            comment="I am scared of heights, nothing above the second floor please.",
        )
        assign_rooms(state, api)
        api.assign_room.assert_called_once()
        _, assigned_room = api.assign_room.call_args[0]
        self.assertLessEqual(assigned_room // 100, 2)

    def test_notice_auto_blocks_and_moves_guest(self):
        state = self._make_state()
        api = MagicMock()
        state.rooms[101].occupied_by = "B1"
        state.bookings["B1"] = BookingState(
            booking_id="B1",
            guest="Kavya Brown",
            room_type="single",
            status="checked_in",
            room=101,
        )
        state.apply_events(
            {
                "hotel_time": "14:13",
                "events": [
                    {
                        "event_id": "E34",
                        "type": "notice",
                        "occurred_at": "14:13",
                        "data": {
                            "text": "A safety inspector is coming. Rooms 101 and 304 must be empty and clean at 17:13 and stay that way for one hour."
                        },
                    }
                ],
            }
        )
        self.assertIn(101, state.blocked_rooms)
        self.assertIn(304, state.blocked_rooms)
        assign_rooms(state, api)
        api.assign_room.assert_called_once()
        _, new_room = api.assign_room.call_args[0]
        self.assertNotIn(new_room, (101, 304))

    def test_bigger_bed_comment(self):
        state = self._make_state()
        api = MagicMock()
        state.bookings["B1463"] = BookingState(
            booking_id="B1463",
            guest="Priya Evans",
            room_type="single",
            status="expected",
            comment="My sister is joining me now, so we need a bigger bed than I booked.",
        )
        assign_rooms(state, api)
        api.assign_room.assert_called_once()
        _, assigned_room = api.assign_room.call_args[0]
        self.assertIn(assigned_room % 10, (3, 4, 5))

    def test_burning_socket_and_next_door_noise(self):
        msg_burn = MessageItem(
            message_id="m_burn",
            booking_id=None,
            text="There is a burning smell coming from the power socket by my bed.",
            received_at="17:00",
            received_at_min=1020,
        )
        topics, escalate, needs_repair, _, _ = _classify_message_deterministic(msg_burn, None)
        self.assertTrue(escalate)
        self.assertIn("safety", topics)

        msg_noise = MessageItem(
            message_id="m_noise",
            booking_id=None,
            text="The people next door have been shouting for an hour. Can someone please talk to them?",
            received_at="16:03",
            received_at_min=963,
        )
        topics_n, esc_n, rep_n, _, _ = _classify_message_deterministic(msg_noise, None)
        self.assertFalse(esc_n)
        self.assertFalse(rep_n)
        self.assertIn("noise", topics_n)
        self.assertNotIn("room_problem", topics_n)


if __name__ == "__main__":
    unittest.main()
