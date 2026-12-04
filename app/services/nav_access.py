"""Institute nav feature visibility/editability overrides (Owner-configurable)."""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.services.institutes import _role_settings, get_membership, require_membership, require_owner

CONFIGURE_SUB_TAB_IDS = (
    "configure.academic-year",
    "configure.fees",
    "configure.sections",
    "configure.subjects",
    "configure.activities",
    "configure.rooms",
    "configure.roles",
    "configure.role-catalog",
    "configure.home-widgets",
)

MATRIX_FEATURE_IDS = (
    "overview",
    "classes",
    "classes.overview",
    "classes.roster",
    "classes.subjects",
    "classes.syllabus",
    "classes.timetable",
    "classes.attendance.take",
    "classes.attendance.mine",
    "classes.assignments.teach",
    "classes.assignments.mine",
    "classes.class-board",
    "classes.progress",
    "classes.fees",
    *CONFIGURE_SUB_TAB_IDS,
    "exams",
    "timetable",
    "attendance",
    "fees",
    "reports",
    "calendar",
    "configure",
    "association",
    "class-board",
    "profile",
    "class-teacher",
    "leave",
    "assignments",
    "messages",
)

LEGACY_FEATURE_IDS = ("classes.attendance", "classes.assignments")

CONFIGURABLE_NAV_IDS = MATRIX_FEATURE_IDS + LEGACY_FEATURE_IDS

MATRIX_ROLES = ("owner", "admin", "principal", "teacher", "student", "parent")
BUILTIN_ROLE_LABELS = {
    "owner": "Owner",
    "admin": "Admin",
    "principal": "Principal",
    "teacher": "Teacher",
    "student": "Student",
    "parent": "Parent",
}
DEFAULT_NAV_ACCESS_EDITORS = ("owner",)

NavRule = dict[str, bool]  # visible, editable


def _empty_overrides() -> dict[str, dict[str, NavRule]]:
    return {}


def _parse_role_items(raw) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        role_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not role_id or role_id in seen or not name:
            continue
        seen.add(role_id)
        out.append({"id": role_id, "name": name[:64]})
    return out


def _default_roles() -> list[dict[str, str]]:
    return [{"id": role_id, "name": BUILTIN_ROLE_LABELS[role_id]} for role_id in MATRIX_ROLES]


def load_role_catalog(db: Session, settings) -> list[dict[str, str]]:
    """Every institute role is stored and can be added or removed."""
    raw = settings.custom_roles
    if isinstance(raw, dict) and raw.get("managed") is True:
        return _parse_role_items(raw.get("items"))
    extras = _parse_role_items(raw) if isinstance(raw, list) else []
    catalog = _default_roles()
    seen = {item["id"] for item in catalog}
    for item in extras:
        if item["id"] not in seen:
            catalog.append(item)
            seen.add(item["id"])
    settings.custom_roles = {"managed": True, "items": catalog}
    db.commit()
    db.refresh(settings)
    return catalog


def allowed_role_ids(settings) -> set[str]:
    raw = settings.custom_roles
    if isinstance(raw, dict) and raw.get("managed") is True:
        return {item["id"] for item in _parse_role_items(raw.get("items"))}
    return set(MATRIX_ROLES) | {item["id"] for item in _parse_role_items(raw)}


def matrix_role_ids(settings) -> list[str]:
    raw = settings.custom_roles
    if isinstance(raw, dict) and raw.get("managed") is True:
        return [item["id"] for item in _parse_role_items(raw.get("items"))]
    extras = [item["id"] for item in _parse_role_items(raw) if item["id"] not in MATRIX_ROLES]
    return [*MATRIX_ROLES, *extras]


def _editor_roles(settings) -> list[str]:
    raw = settings.nav_access_editor_roles
    allowed = allowed_role_ids(settings)
    if not isinstance(raw, list) or not raw:
        return list(DEFAULT_NAV_ACCESS_EDITORS)
    out: list[str] = []
    for role in raw:
        if role in allowed and role not in out:
            out.append(role)
    return out or list(DEFAULT_NAV_ACCESS_EDITORS)


def can_edit_nav_access(db: Session, institute_id: str, user_id: str) -> bool:
    member = get_membership(db, institute_id, user_id)
    if not member:
        return False
    if member.role == "owner":
        return True
    return member.role in _editor_roles(_role_settings(db, institute_id))


def require_nav_access_editor(db: Session, institute_id: str, user_id: str):
    member = require_membership(db, institute_id, user_id)
    if not can_edit_nav_access(db, institute_id, user_id):
        raise PermissionError("Permission to edit roles & navigation required")
    return member


def get_nav_access_overrides(db: Session, institute_id: str) -> dict[str, dict[str, NavRule]]:
    settings = _role_settings(db, institute_id)
    raw = settings.nav_access_overrides
    if not raw or not isinstance(raw, dict):
        return _empty_overrides()
    return _sanitize_overrides(raw, allowed_role_ids(settings))


def _sanitize_overrides(raw: dict, allowed: set[str]) -> dict[str, dict[str, NavRule]]:
    out: dict[str, dict[str, NavRule]] = {}
    for feature_id, by_role in raw.items():
        if feature_id not in CONFIGURABLE_NAV_IDS or not isinstance(by_role, dict):
            continue
        role_map: dict[str, NavRule] = {}
        for role, rule in by_role.items():
            if role not in allowed or not isinstance(rule, dict):
                continue
            visible = rule.get("visible")
            editable = rule.get("editable")
            if visible is None and editable is None:
                continue
            role_map[role] = {
                "visible": bool(visible) if visible is not None else True,
                "editable": bool(editable) if editable is not None else True,
            }
        if role_map:
            out[feature_id] = role_map
    return out


def get_display_labels(db: Session, institute_id: str) -> dict[str, str]:
    settings = _role_settings(db, institute_id)
    return _sanitize_labels(settings.nav_display_labels)


def _sanitize_labels(raw) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for feature_id, label in raw.items():
        if feature_id not in CONFIGURABLE_NAV_IDS or not isinstance(label, str):
            continue
        name = label.strip()
        if not name or len(name) > 80:
            continue
        out[feature_id] = name
    return out


def _matrix_payload(db: Session, institute_id: str, settings, member) -> dict:
    return {
        "featureIds": list(MATRIX_FEATURE_IDS),
        "roles": matrix_role_ids(settings),
        "customRoleIds": [role_id for role_id in matrix_role_ids(settings) if role_id not in MATRIX_ROLES],
        "overrides": get_nav_access_overrides(db, institute_id),
        "displayLabels": get_display_labels(db, institute_id),
        "editorRoles": _editor_roles(settings),
        "canEditEditorRoles": member.role == "owner",
    }


def get_nav_access_matrix(db: Session, institute_id: str, user_id: str) -> dict:
    member = require_nav_access_editor(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    load_role_catalog(db, settings)
    return _matrix_payload(db, institute_id, settings, member)


def get_nav_access_effective(db: Session, institute_id: str, user_id: str) -> dict:
    member = require_membership(db, institute_id, user_id)
    return {
        "role": member.role,
        "overrides": get_nav_access_overrides(db, institute_id),
        "displayLabels": get_display_labels(db, institute_id),
        "canEditNavAccess": can_edit_nav_access(db, institute_id, user_id),
    }


def update_nav_access_matrix(db: Session, institute_id: str, user_id: str, body) -> dict:
    require_nav_access_editor(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    load_role_catalog(db, settings)
    member = require_membership(db, institute_id, user_id)
    if body.editor_roles is not None:
        require_owner(db, institute_id, user_id)
        roles: list[str] = []
        for role in body.editor_roles or []:
            if role in allowed_role_ids(settings) and role not in roles:
                roles.append(role)
        settings.nav_access_editor_roles = roles or list(DEFAULT_NAV_ACCESS_EDITORS)
    raw: dict = {}
    for feature_id, by_role in (body.overrides or {}).items():
        if feature_id not in CONFIGURABLE_NAV_IDS:
            continue
        role_map = {}
        allowed = allowed_role_ids(settings)
        for role, rule in (by_role or {}).items():
            if role not in allowed:
                continue
            role_map[role] = {
                "visible": rule.visible if rule.visible is not None else True,
                "editable": rule.editable if rule.editable is not None else True,
            }
        if role_map:
            raw[feature_id] = role_map
    settings.nav_access_overrides = raw
    if body.display_labels is not None:
        settings.nav_display_labels = _sanitize_labels(body.display_labels)
    db.commit()
    db.refresh(settings)
    return _matrix_payload(db, institute_id, settings, member)


def _role_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:32]


def list_institute_roles(db: Session, institute_id: str, user_id: str) -> dict:
    require_nav_access_editor(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    return {"roles": load_role_catalog(db, settings)}


def add_institute_role(db: Session, institute_id: str, user_id: str, name: str) -> dict:
    require_nav_access_editor(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    label = name.strip()
    role_id = _role_slug(label)
    if not role_id or not label:
        raise ValueError("Enter a role name")
    catalog = load_role_catalog(db, settings)
    if role_id in {item["id"] for item in catalog}:
        raise ValueError("That role already exists")
    catalog.append({"id": role_id, "name": label[:64]})
    settings.custom_roles = {"managed": True, "items": catalog}
    db.commit()
    return list_institute_roles(db, institute_id, user_id)


def delete_institute_role(db: Session, institute_id: str, user_id: str, role_id: str) -> dict:
    require_nav_access_editor(db, institute_id, user_id)
    settings = _role_settings(db, institute_id)
    catalog = load_role_catalog(db, settings)
    kept = [item for item in catalog if item["id"] != role_id]
    if len(kept) == len(catalog):
        raise ValueError("Role not found")
    settings.custom_roles = {"managed": True, "items": kept}
    db.commit()
    return list_institute_roles(db, institute_id, user_id)
