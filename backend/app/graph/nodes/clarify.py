"""Compatibility entry point for clarification consumers."""

from app.services.ai_dialog import preview_turn, run_dialog


async def clarify_node(user_input, history=None, travel_request=None, *, sessions=None,
                       user_id=None, thread_id=None, expected_turn=None):
    if sessions is None:
        return await preview_turn(user_input, history, travel_request)
    return await run_dialog(sessions, user_id, thread_id, user_input, history, travel_request, expected_turn)
