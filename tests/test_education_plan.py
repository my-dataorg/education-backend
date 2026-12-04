from datetime import date

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.db.session import get_db
from app.models import (
    Base,
    Activity,
    AttendanceRecord,
    Branch,
    Institute,
    InstituteCalendarEvent,
    InstituteInvitation,
    InstituteMember,
    Section,
    SectionAttendanceDay,
    SectionMember,
    SectionSubject,
    TeacherSubjectAssignment,
)
from app.schemas import ScheduleUpdate
from app.services import invitations, subjects
from app.services.schedule import replace_schedule
from app.services.sections import get_section_overview


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(db: Session):
    def override_db():
        yield db

    main.app.dependency_overrides[get_db] = override_db
    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "owner", "email": "owner@example.com", "token": "test"}
    )
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def add_institute(db: Session, *, user_id: str = "owner") -> Institute:
    institute = Institute(id="institute-1", name="School", join_code="SCHOOL")
    db.add(institute)
    db.add(InstituteMember(institute_id=institute.id, user_id=user_id, role="owner"))
    db.commit()
    return institute


def test_institute_creation_requires_subscription(db: Session):
    def override_db():
        yield db

    def no_subscription():
        raise HTTPException(status_code=403, detail="Education subscription required")

    main.app.dependency_overrides[get_db] = override_db
    main.app.dependency_overrides[main.require_education_subscription] = no_subscription
    try:
        response = TestClient(main.app).post(
            "/v1/institutes",
            json={
                "name": "School",
                "contactName": "Anita Rao",
                "phone": "9876543210",
                "address": "12 Lake Road",
                "city": "Hyderabad",
            },
        )
        assert response.status_code == 403
        assert db.scalar(select(func.count()).select_from(Institute)) == 0
    finally:
        main.app.dependency_overrides.clear()


def test_create_institute_stores_contact_on_main_campus():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()

    def override_db():
        yield session

    main.app.dependency_overrides[get_db] = override_db
    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "owner", "email": "owner@example.com", "token": "test"}
    )
    try:
        response = TestClient(main.app).post(
            "/v1/institutes",
            json={
                "name": "Riverside Academy",
                "contactName": "Anita Rao",
                "phone": "9876543210",
                "address": "12 Lake Road",
                "city": "Hyderabad",
                "state": "Telangana",
                "postalCode": "500001",
            },
        )
        assert response.status_code == 201
        institute = session.scalar(select(Institute).where(Institute.name == "Riverside Academy"))
        assert institute is not None
        assert institute.contact_name == "Anita Rao"
        assert institute.phone == "9876543210"
        assert institute.address == "12 Lake Road"
        assert institute.city == "Hyderabad"
        branch = session.scalar(select(Branch).where(Branch.institute_id == institute.id))
        assert branch is not None
        assert branch.is_primary is True
        assert branch.name == "Main campus"
        assert branch.phone == institute.phone
        assert branch.address == institute.address
        assert branch.city == institute.city
        assert branch.state == "Telangana"
        assert branch.postal_code == "500001"
    finally:
        main.app.dependency_overrides.clear()
        session.close()


def test_non_owner_cannot_invite_or_assign_section_member(db: Session, client: TestClient):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="1")
    db.add(section)
    db.commit()

    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "staff", "email": "staff@example.com", "token": "test"}
    )
    invite = client.post(
        f"/v1/institutes/{institute.id}/invitations",
        json={"userId": "teacher", "role": "teacher"},
    )
    assign = client.post(
        f"/v1/sections/{section.id}/members",
        json={"userId": "teacher", "memberType": "teacher"},
    )

    assert invite.status_code == 403
    assert assign.status_code == 403


def test_invitation_acceptance_is_idempotent_and_subscribes_user(db: Session, monkeypatch):
    institute = add_institute(db)
    invitation = InstituteInvitation(
        id="invitation-1",
        institute_id=institute.id,
        invitee_user_id="teacher",
        invitee_email="teacher@example.com",
        role="teacher",
        status="pending",
        invited_by="owner",
    )
    db.add(invitation)
    db.commit()

    subscriptions = []
    monkeypatch.setattr(
        invitations,
        "on_member_joined",
        lambda _db, _institute_id, user_id, _role, email="": subscriptions.append(user_id),
    )
    monkeypatch.setattr(invitations, "notify_user", lambda *args, **kwargs: None)

    first = invitations.accept_invitation(db, invitation.id, "teacher", "TEACHER@example.com")
    second = invitations.accept_invitation(db, invitation.id, "teacher", "teacher@example.com")

    assert first.id == second.id
    assert invitation.status == "accepted"
    assert subscriptions == ["teacher"]
    assert db.scalar(
        select(func.count()).select_from(InstituteMember).where(InstituteMember.user_id == "teacher")
    ) == 1


def test_owner_can_create_link_and_assign_subject(db: Session):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="1")
    db.add_all(
        [
            section,
            InstituteMember(institute_id=institute.id, user_id="teacher", role="teacher"),
            SectionMember(section_id=section.id, user_id="teacher", member_type="teacher"),
        ]
    )
    db.commit()

    subject = subjects.create_subject(db, institute.id, " Mathematics ")
    subjects.link_subject(db, section.id, subject.id)
    subjects.assign_teacher(db, section.id, subject.id, "teacher")

    assert subject.name == "Mathematics"
    assert db.scalar(select(SectionSubject).where(SectionSubject.section_id == section.id))
    assert db.scalar(
        select(TeacherSubjectAssignment).where(
            TeacherSubjectAssignment.section_id == section.id,
            TeacherSubjectAssignment.teacher_id == "teacher",
        )
    )


def test_non_member_cannot_access_institute(db: Session, client: TestClient):
    institute = add_institute(db)
    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "outsider", "email": "outsider@example.com", "token": "test"}
    )

    response = client.get(f"/v1/institutes/{institute.id}")

    assert response.status_code == 403


def test_schedule_requires_subject_enrollment_link(db: Session):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="1")
    db.add(section)
    db.commit()
    subject = subjects.create_subject(db, institute.id, "Mathematics")
    subjects.link_subject(db, section.id, subject.id)

    body = ScheduleUpdate(
        revision=1,
        settings={
            "timezone": "Asia/Kolkata",
            "schoolStart": "08:00",
            "schoolEnd": "15:00",
            "weekdays": [1],
        },
        slots=[
            {
                "id": "slot-1",
                "label": "Mathematics",
                "kind": "instruction",
                "start": "08:00",
                "end": "08:45",
                "position": 0,
            }
        ],
        entries=[
            {
                "id": "entry-1",
                "dayOfWeek": 1,
                "slotId": "slot-1",
                "sectionId": section.id,
                "subjectId": subject.id,
            }
        ],
    )

    result = replace_schedule(db, institute.id, body)

    assert result["entries"][0]["subjectId"] == subject.id
    assert result["entries"][0]["teacherId"] is None


def test_student_attendance_is_scoped_to_current_student(db: Session, client: TestClient):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="1")
    db.add_all(
        [
            section,
            InstituteMember(institute_id=institute.id, user_id="student-1", role="student"),
            InstituteMember(institute_id=institute.id, user_id="student-2", role="student"),
            SectionMember(section_id=section.id, user_id="student-1", member_type="student"),
            SectionMember(section_id=section.id, user_id="student-2", member_type="student"),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-1",
                attendance_date=date(2026, 10, 13),
                status="present",
                marked_by="teacher",
            ),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-2",
                attendance_date=date(2026, 10, 13),
                status="absent",
                marked_by="teacher",
            ),
        ]
    )
    db.commit()
    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "student-1", "email": "student-1@example.com", "token": "test"}
    )

    response = client.get(
        f"/v1/sections/{section.id}/attendance?attendance_date=2026-10-13"
    )

    assert response.status_code == 200
    assert response.json() == [
        {
            "studentId": "student-1",
            "attendanceDate": "2026-10-13",
            "status": "present",
            "markedBy": "teacher",
        }
    ]


def test_student_attendance_history_self_teacher_and_draft(db: Session, client: TestClient):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="7")
    db.add_all(
        [
            section,
            InstituteMember(institute_id=institute.id, user_id="student-1", role="student"),
            InstituteMember(institute_id=institute.id, user_id="student-2", role="student"),
            InstituteMember(institute_id=institute.id, user_id="teacher-1", role="teacher"),
            SectionMember(section_id=section.id, user_id="student-1", member_type="student"),
            SectionMember(section_id=section.id, user_id="student-2", member_type="student"),
            SectionMember(section_id=section.id, user_id="teacher-1", member_type="teacher"),
            SectionAttendanceDay(
                section_id=section.id,
                attendance_date=date(2026, 10, 13),
                publish_state="submitted",
                marked_by="teacher-1",
            ),
            SectionAttendanceDay(
                section_id=section.id,
                attendance_date=date(2026, 10, 14),
                publish_state="draft",
                marked_by="teacher-1",
            ),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-1",
                attendance_date=date(2026, 10, 13),
                status="present",
                marked_by="teacher-1",
            ),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-1",
                attendance_date=date(2026, 10, 14),
                status="absent",
                marked_by="teacher-1",
            ),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-2",
                attendance_date=date(2026, 10, 13),
                status="absent",
                marked_by="teacher-1",
            ),
        ]
    )
    db.commit()

    history_url = (
        f"/v1/sections/{section.id}/students/student-1/attendance"
        "?start_date=2026-10-01&end_date=2026-10-31"
    )

    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "student-1", "email": "s1@example.com", "token": "test"}
    )
    own = client.get(history_url)
    assert own.status_code == 200
    body = own.json()
    assert body["summary"]["present"] == 1
    assert body["summary"]["absent"] == 0
    assert len(body["records"]) == 1
    assert body["records"][0]["date"] == "2026-10-13"

    other = client.get(
        f"/v1/sections/{section.id}/students/student-2/attendance"
        "?start_date=2026-10-01&end_date=2026-10-31"
    )
    assert other.status_code == 403

    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "teacher-1", "email": "t@example.com", "token": "test"}
    )
    teacher_view = client.get(
        f"/v1/sections/{section.id}/students/student-2/attendance"
        "?start_date=2026-10-01&end_date=2026-10-31"
    )
    assert teacher_view.status_code == 200
    assert teacher_view.json()["summary"]["absent"] == 1


def test_student_attendance_skips_institute_holidays(db: Session, client: TestClient):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="7")
    db.add_all(
        [
            section,
            InstituteMember(institute_id=institute.id, user_id="student-1", role="student"),
            SectionMember(section_id=section.id, user_id="student-1", member_type="student"),
            InstituteCalendarEvent(
                institute_id=institute.id,
                title="Gandhi Jayanti holiday",
                event_date=date(2026, 10, 2),
                created_by="owner",
            ),
            InstituteCalendarEvent(
                institute_id=institute.id,
                title="Science quiz",
                event_date=date(2026, 10, 13),
                created_by="owner",
            ),
            SectionAttendanceDay(
                section_id=section.id,
                attendance_date=date(2026, 10, 2),
                publish_state="submitted",
                marked_by="teacher-1",
            ),
            SectionAttendanceDay(
                section_id=section.id,
                attendance_date=date(2026, 10, 13),
                publish_state="submitted",
                marked_by="teacher-1",
            ),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-1",
                attendance_date=date(2026, 10, 2),
                status="absent",
                marked_by="teacher-1",
            ),
            AttendanceRecord(
                section_id=section.id,
                student_id="student-1",
                attendance_date=date(2026, 10, 13),
                status="present",
                marked_by="teacher-1",
            ),
        ]
    )
    db.commit()
    main.app.dependency_overrides[main.require_education_subscription] = (
        lambda: {"id": "student-1", "email": "s1@example.com", "token": "test"}
    )

    response = client.get(
        f"/v1/sections/{section.id}/students/student-1/attendance"
        "?start_date=2026-10-01&end_date=2026-10-31"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["present"] == 1
    assert body["summary"]["absent"] == 0
    assert body["summary"]["workingDays"] == 1
    assert [row["date"] for row in body["records"]] == ["2026-10-13"]


def test_section_overview_lists_roster_for_enrolled_student(db: Session):
    institute = add_institute(db)
    section = Section(id="section-1", institute_id=institute.id, name="A", class_name="7")
    db.add_all(
        [
            section,
            InstituteMember(institute_id=institute.id, user_id="student-1", role="student"),
            InstituteMember(institute_id=institute.id, user_id="teacher-1", role="teacher"),
            SectionMember(section_id=section.id, user_id="student-1", member_type="student"),
            SectionMember(section_id=section.id, user_id="student-2", member_type="student"),
            TeacherSubjectAssignment(
                section_id=section.id,
                subject_id="sub-1",
                teacher_id="teacher-1",
            ),
        ]
    )
    db.commit()

    data = get_section_overview(db, section.id, "student-1")

    assert len(data["students"]) == 2
    assert data["teacherCount"] == 1
    assert len(data["teachers"]) == 1
    assert data["teachers"][0]["userId"] == "teacher-1"


def test_schedule_supports_combined_special_activity_day(db: Session):
    institute = add_institute(db)
    sections = [
        Section(id="section-a", institute_id=institute.id, name="A", class_name="7"),
        Section(id="section-b", institute_id=institute.id, name="B", class_name="7"),
    ]
    db.add_all(
        [
            *sections,
            InstituteMember(institute_id=institute.id, user_id="teacher-1", role="teacher"),
            SectionMember(section_id="section-a", user_id="teacher-1", member_type="teacher"),
            SectionMember(section_id="section-b", user_id="teacher-1", member_type="teacher"),
            Activity(id="games", institute_id=institute.id, name="Games"),
        ]
    )
    db.commit()

    body = ScheduleUpdate(
        revision=1,
        settings={"schoolStart": "08:00", "schoolEnd": "15:00", "weekdays": [1, 5]},
        slots=[],
        entries=[],
        specialDays=[
            {
                "date": "2026-10-09",
                "label": "Sports day",
                "replaceRegular": True,
                "activities": [
                    {
                        "activityId": "games",
                        "start": "10:30",
                        "end": "11:15",
                        "position": 0,
                        "sectionIds": ["section-a", "section-b"],
                        "teacherIds": ["teacher-1"],
                    }
                ],
            }
        ],
    )

    result = replace_schedule(db, institute.id, body)

    activity = result["specialDays"][0]["activities"][0]
    assert result["specialDays"][0]["label"] == "Sports day"
    assert activity["sectionIds"] == ["section-a", "section-b"]
    assert activity["teacherIds"] == ["teacher-1"]


def test_schedule_rejects_teacher_period_conflicts(db: Session):
    institute = add_institute(db)
    sections = [
        Section(id="section-a", institute_id=institute.id, name="A", class_name="7"),
        Section(id="section-b", institute_id=institute.id, name="B", class_name="7"),
    ]
    db.add_all(
        [
            *sections,
            InstituteMember(institute_id=institute.id, user_id="teacher-1", role="teacher"),
        ]
    )
    db.commit()
    first = subjects.create_subject(db, institute.id, "Mathematics")
    for section in sections:
        subjects.link_subject(db, section.id, first.id)

    body = ScheduleUpdate(
        revision=1,
        settings={"schoolStart": "08:00", "schoolEnd": "15:00", "weekdays": [1]},
        slots=[
            {"id": "slot-1", "label": "Math", "kind": "instruction", "start": "08:00", "end": "08:45", "position": 0},
        ],
        entries=[
            {"dayOfWeek": 1, "slotId": "slot-1", "sectionId": section.id, "subjectId": first.id, "teacherId": "teacher-1"}
            for section in sections
        ],
    )

    with pytest.raises(ValueError, match="teacher"):
        replace_schedule(db, institute.id, body)
