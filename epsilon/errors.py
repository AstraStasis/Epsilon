"""Deterministic presentation boundary for tool failures; diagnostics stay in logs."""
import re


def user_error(message):
    text = str(message)
    if text.startswith("It didn't compile:"):
        return "The program didn't compile. The compiler details are saved in the log."
    if re.search(r"Traceback|HRESULT|COMException|\(-?\d{7,},|exited with code|(?:Error|Exception):", text):
        return "That operation failed. The technical details are saved in the log."
    if text.startswith("I couldn't finish ") and ": " in text:
        return text.split(": ", 1)[0] + ". The technical details are saved in the log."
    return text
