"""Review due events. Delete only a named, expired event with --apply EVENT_ID."""
import argparse
from datetime import datetime, timezone, timedelta
from app.database import db_service


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", metavar="EVENT_ID")
    args = parser.parse_args()
    for event in db_service.get_all_events():
        event_id = event["id"]
        days = int(db_service.get_event_settings(event_id)["retention_days"])
        expiry = datetime.fromisoformat(event["created_at"]) + timedelta(days=days)
        if days > 0 and expiry <= datetime.now(timezone.utc):
            print("Due", event_id, expiry.isoformat())
            if args.apply == event_id:
                db_service.delete_event(event_id)
                print("Deleted", event_id)


if __name__ == "__main__":
    main()
