from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    Assignment,
    AttendanceRecord,
    Exam,
    InstituteJoinRequest,
    InstituteMember,
    InstitutePost,
    MarkEntry,
    Section,
    SectionMember,
    Submission,
)
from app.roles import STAFF_ROLES
from app.services.academic_years import get_active_academic_year_bounds
from app.services.institutes import _role_settings, require_membership
from app.services.members_roster import _counts


def get_owner_overview(
    db: Session,
    institute_id: str,
    user_id: str,
    campus_id: str | None,
    day: date,
) -> dict:
    member = require_membership(db, institute_id, user_id)
    if member.role not in {"owner", "principal", "admin"}:
        raise PermissionError("Owner, principal, or admin role required")

    sections_query = select(Section).where(Section.institute_id == institute_id)
    if campus_id:
        sections_query = sections_query.where(Section.branch_id == campus_id)
    sections = sorted(
        db.scalars(sections_query.order_by(Section.class_name, Section.name)),
        key=lambda section: (
            int(section.class_name) if section.class_name.isdigit() else 999,
            section.name,
        ),
    )
    section_ids = [section.id for section in sections]

    members = list(
        db.scalars(
            select(SectionMember).where(SectionMember.section_id.in_(section_ids))
        )
    ) if section_ids else []

    if campus_id:
        campus_counts = _counts(db, institute_id, campus_id)
        student_total = campus_counts["students"]
        staff_total = campus_counts["staff"]
    else:
        student_total = len({row.user_id for row in members if row.member_type == "student"})
        staff_total = (
            db.scalar(
                select(func.count())
                .select_from(InstituteMember)
                .where(
                    InstituteMember.institute_id == institute_id,
                    InstituteMember.role.in_(STAFF_ROLES),
                )
            )
            or 0
        )

    attendance = list(
        db.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.section_id.in_(section_ids),
                AttendanceRecord.attendance_date == day,
            )
        )
    ) if section_ids else []
    attendance_by_section = []
    for section in sections:
        rows = [row for row in attendance if row.section_id == section.id]
        present = sum(row.status in {"present", "late"} for row in rows)
        attendance_by_section.append(
            {
                "sectionId": section.id,
                "label": f"{section.class_name}-{section.name}",
                "marked": bool(rows),
                "present": present,
                "total": len(rows),
                "percent": round(present / len(rows) * 100) if rows else None,
            }
        )

    year_start, year_end, _year_label = get_active_academic_year_bounds(db, institute_id)
    year_end = min(year_end, day)
    year_counts = dict(
        db.execute(
            select(AttendanceRecord.status, func.count())
            .where(
                AttendanceRecord.section_id.in_(section_ids),
                AttendanceRecord.attendance_date >= year_start,
                AttendanceRecord.attendance_date <= year_end,
            )
            .group_by(AttendanceRecord.status)
        ).all()
    ) if section_ids else {}
    year_present = year_counts.get("present", 0) + year_counts.get("late", 0)
    year_marked = year_present + year_counts.get("absent", 0) + year_counts.get("excused", 0)
    mark_totals = db.execute(
        select(
            func.coalesce(func.sum(MarkEntry.marks_obtained), 0),
            func.coalesce(func.sum(Exam.max_marks), 0),
        )
        .join(Exam, Exam.id == MarkEntry.exam_id)
        .where(
            Exam.institute_id == institute_id,
            Exam.status == "published",
            MarkEntry.marks_obtained.is_not(None),
        )
    ).one()
    marks_got, marks_max = int(mark_totals[0] or 0), int(mark_totals[1] or 0)
    join_requests = db.scalar(
        select(func.count()).select_from(InstituteJoinRequest).where(
            InstituteJoinRequest.institute_id == institute_id,
            InstituteJoinRequest.status == "pending",
        )
    ) or 0
    pending_sections = sum(not item["marked"] for item in attendance_by_section)
    assignments = list(
        db.scalars(
            select(Assignment).where(
                Assignment.section_id.in_(section_ids),
                Assignment.created_by.is_not(None),
                Assignment.due_date >= day - timedelta(days=30),
            )
        )
    ) if section_ids else []
    assignment_ids = [item.id for item in assignments]
    submissions = db.scalar(
        select(func.count()).select_from(Submission).where(
            Submission.assignment_id.in_(assignment_ids)
        )
    ) if assignment_ids else 0
    expected = sum(
        sum(row.member_type == "student" for row in members if row.section_id == item.section_id)
        for item in assignments
    )

    upcoming = [
        {
            "id": item.id,
            "type": "assignment",
            "title": item.title,
            "date": item.due_date.isoformat(),
            "sectionId": item.section_id,
        }
        for item in sorted(assignments, key=lambda item: item.due_date or day)[:5]
        if item.due_date
    ]
    posts = list(
        db.scalars(
            select(InstitutePost)
            .where(InstitutePost.institute_id == institute_id)
            .order_by(InstitutePost.created_at.desc())
            .limit(3)
        )
    )
    attention = []
    if join_requests:
        attention.append({"kind": "join_requests", "count": join_requests, "label": f"{join_requests} join requests waiting"})
    if pending_sections and datetime.now().hour >= 10:
        attention.append({"kind": "attendance", "count": pending_sections, "label": f"{pending_sections} classes have not marked attendance today"})

    return {
        "stats": {
            "students": student_total,
            "staff": staff_total,
            "attendancePercent": (
                round(sum(item["present"] for item in attendance_by_section) / sum(item["total"] for item in attendance_by_section) * 100)
                if attendance and sum(item["total"] for item in attendance_by_section)
                else None
            ),
            "academicAttendancePercent": round(year_present / year_marked * 100) if year_marked else None,
            "marksPercent": round(marks_got / marks_max * 100) if marks_max else None,
            "unmarkedClasses": pending_sections,
            "assignmentCompletionPercent": round(submissions / expected * 100) if expected else None,
            "pendingApprovals": join_requests,
        },
        "attention": attention,
        "attendanceByClass": attendance_by_section,
        "upcoming": upcoming,
        "posts": [
            {"id": post.id, "title": post.title, "body": post.body, "createdAt": post.created_at}
            for post in posts
        ],
    }


def get_overview_widgets(db: Session, institute_id: str, user_id: str) -> dict:
    require_membership(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    raw = settings.overview_widgets
    return {"widgets": raw if isinstance(raw, dict) else None}


def save_overview_widgets(db: Session, institute_id: str, user_id: str, widgets: dict) -> dict:
    from app.services.nav_access import require_nav_access_editor

    require_nav_access_editor(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    settings.overview_widgets = _clean_widgets(widgets)
    db.commit()
    return {"widgets": settings.overview_widgets}


def _clean_widgets(raw: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not isinstance(raw, dict):
        return out
    for widget_id, roles in raw.items():
        if not isinstance(widget_id, str) or not isinstance(roles, list):
            continue
        if len(widget_id) > 64 or not widget_id.replace(".", "").replace("-", "").isalnum():
            continue
        cleaned = []
        for role in roles:
            if isinstance(role, str) and role.replace("-", "").isalnum() and len(role) <= 32 and role not in cleaned:
                cleaned.append(role)
        out[widget_id] = cleaned
    return out
