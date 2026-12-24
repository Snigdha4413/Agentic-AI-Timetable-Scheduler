"""Gemini function-calling wrapper for read-only timetable queries."""

import os
from datetime import date

import chat_tools


def _missing_google_genai():
    return "The chatbot is unavailable because the google-genai SDK is not installed."


def model_name() -> str:
    return os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite"      # gemini-2.0-flash was shut down in June 2026


def respond(engine, prompt: str, today: date, history=()) -> str:
    """Send one admin prompt to Gemini with read-only timetable tools."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return ("The chatbot is unavailable: GEMINI_API_KEY is missing. "
                "Set it in the environment or Streamlit secrets.")
    try:
        from google import genai
        from google.genai import types
    except Exception:
        return _missing_google_genai()

    chat_tools.set_engine(engine)
    model = model_name()
    system = (
        "You are an admin timetable assistant. Use only the provided read-only functions "
        "for timetable facts. Never generate or execute SQL and never change data. "
        f"Today's date is {today.isoformat()} ({today.strftime('%A')}). "
        "Map user dates to YYYY-MM-DD and weekdays using this convention: "
        "Mon=Monday, Tue=Tuesday, Wed=Wednesday, Thu=Thursday, Fri=Friday, "
        "Sat=Saturday, Sun=Sunday. Hours are 24-hour start times. "
        "If date or time is missing, ask a focused question rather than guessing. "
        "Every answer must state the date and time checked. "
        "Use partial name matching tool results; if a tool asks which match, ask the user."
    )
    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model,
            contents=[types.Content(role="user" if m["role"] == "user" else "model",
                                    parts=[types.Part(text=m["content"])]) for m in list(history)[-8:]]
            + [types.Content(role="user", parts=[types.Part(text=prompt)])],
            config=types.GenerateContentConfig(
                system_instruction=system,
                tools=[
                    chat_tools.is_teacher_free,
                    chat_tools.teacher_schedule,
                    chat_tools.free_teachers,
                    chat_tools.free_rooms,
                    chat_tools.room_schedule,
                    chat_tools.class_schedule,
                    chat_tools.timetable_status,
                    chat_tools.sheet_changes,
                    chat_tools.substitutes,
                ],
            ),
        )
        text = getattr(response, "text", None)
        if text:
            return text
        return "The chatbot could not produce a response. Please try again."
    except Exception as exc:
        return f"The chatbot API failed: {type(exc).__name__}: {exc}"
