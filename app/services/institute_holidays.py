import re
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import InstituteCalendarEvent

# Same words the notices calendar uses to paint a day as a holiday.
_HOLIDAY_TITLE = re.compile(
    r"holiday|dussehra|duessehra|diwali|independence|republic|gandhi|janmashtami|ganesh|milad|guru nanak",
    re.IGNORECASE,
)


def is_holiday_title(title: str) -> bool:
    return bool(_HOLIDAY_TITLE.search(title or ""))


def holiday_dates(
    db: Session,
    institute_id: str,
    start: date | None = None,
    end: date | None = None,
) -> set[date]:
    stmt = select(InstituteCalendarEvent.event_date, InstituteCalendarEvent.title).where(
        InstituteCalendarEvent.institute_id == institute_id
    )
    if start is not None:
        stmt = stmt.where(InstituteCalendarEvent.event_date >= start)
    if end is not None:
        stmt = stmt.where(InstituteCalendarEvent.event_date <= end)
    return {event_date for event_date, title in db.execute(stmt) if is_holiday_title(title)}
