"""One-time Google sign-in for Epsilon (Calendar, Gmail, Tasks, Contacts).

1. In https://console.cloud.google.com create a project (any name).
2. APIs & Services > Library: enable Google Calendar API, Gmail API, Google Tasks API and People API.
3. APIs & Services > OAuth consent screen: User type External, add your own Google address as a
   test user. (Optional: click "Publish app" so the sign-in doesn't expire every 7 days; Google then
   shows an "unverified app" warning that you can accept because you made the app.)
4. APIs & Services > Credentials > Create credentials > OAuth client ID > Desktop app.
   Download the JSON and save it as  secrets/google_client.json  in this folder.
5. Run:  .venv\\Scripts\\python.exe setup_google.py
   A browser opens; sign in and allow access. The token is stored in secrets/google_token.json.

Use --check to test an existing sign-in, or --sign-out to delete the stored token.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main():
    # Run under the project's .venv (where the Google libraries live) even if started with another Python.
    venv = Path(__file__).resolve().parent / ".venv"
    if Path(sys.prefix).resolve() != venv.resolve() and (venv / "Scripts" / "python.exe").is_file():
        import subprocess
        raise SystemExit(subprocess.call([str(venv / "Scripts" / "python.exe"), __file__, *sys.argv[1:]]))
    from epsilon import google_apps
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="test the stored sign-in")
    parser.add_argument("--sign-out", action="store_true", help="delete the stored token")
    args = parser.parse_args()
    if args.sign_out:
        google_apps.TOKEN_FILE.unlink(missing_ok=True)
        print("Signed out; the stored Google token was deleted.")
        return
    if not args.check:
        google_apps.SECRETS.mkdir(exist_ok=True)
        if not google_apps.CLIENT_FILE.is_file():
            print(__doc__)
            print(f"\nMissing {google_apps.CLIENT_FILE}. Follow steps 1-4 above first.")
            raise SystemExit(1)
        google_apps.credentials(interactive=True)
        print("Signed in. Token saved to", google_apps.TOKEN_FILE)
    apps = google_apps.GoogleApps({})
    for name, call in (("Calendar", apps.calendar_events), ("Gmail", lambda: apps.gmail_inbox(max_results=1)),
                       ("Tasks", apps.tasks_list)):
        result = call()
        print(f"{name}: {'OK' if result.ok else 'FAILED'} - {result.message[:120]}")


if __name__ == "__main__":
    main()
