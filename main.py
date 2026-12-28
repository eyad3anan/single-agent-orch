import argparse
from datetime import date
from pathlib import Path

from support_agent import db

SUPPORT_DB = Path(__file__).parent / "support.db"


def seed() -> None:
    if db.has_activity(SUPPORT_DB):
        answer = input("This erases the refunds and emails in support.db. Continue? [y/N] ")
        if answer.strip().lower() != "y":
            print("Nothing changed.")
            return
    db.seed(SUPPORT_DB, date.today())
    print(f"Created {len(db.SAMPLE_ORDERS)} sample orders in {SUPPORT_DB.name}.")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Refund operations agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="create the sample orders")
    parser.parse_args(argv)
    seed()


if __name__ == "__main__":
    main()
