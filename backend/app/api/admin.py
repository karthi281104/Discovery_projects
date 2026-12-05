from datetime import datetime, timedelta, timezone
import hmac
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    clear_admin_session_cookies,
    create_access_token,
    decode_access_token,
    generate_csrf_token,
    get_client_ip,
    get_current_admin,
    login_rate_limiter,
    record_admin_audit,
    set_admin_session_cookies,
    verify_password,
)
from app.db.dependencies import get_db
from app.models import AdminAuditLog, AdminUser, Category, Event, Location
from app.schemas import (
    AdminAuditLogRead,
    AdminMetrics,
    BulkEventActionRequest,
    BulkEventActionResponse,
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    EventCreate,
    EventList,
    EventRead,
    EventStatus,
    EventUpdate,
    LocationCreate,
    LocationRead,
    LocationUpdate,
    LoginRequest,
    TokenResponse,
)
from app.services import (
    auto_categorize_events,
    bulk_event_action,
    create_category,
    create_event,
    create_location,
    delete_category,
    delete_event,
    delete_location,
    get_admin_metrics,
    list_events,
    set_event_status,
    toggle_event_feature,
    update_category,
    update_event,
    update_location,
)

from app.api.discovery import router as discovery_router

router = APIRouter(prefix="/admin", tags=["admin"])
router.include_router(discovery_router)


def auth(admin: AdminUser = Depends(get_current_admin)) -> AdminUser:
    return admin


# ==========================================
# Authentication & Metrics
# ==========================================

@router.post("/login", response_model=TokenResponse)
def login(
    data: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request)
    retry_after = login_rate_limiter.check_allowed(client_ip, data.email)
    if retry_after is not None:
        record_admin_audit(
            db,
            action="login_throttled",
            admin_email=data.email,
            request=request,
            details={"retry_after": retry_after},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts. Try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )

    admin = db.scalar(select(AdminUser).where(AdminUser.email == data.email, AdminUser.is_active.is_(True)))
    if not admin or not verify_password(data.password, admin.password_hash):
        wait_seconds = login_rate_limiter.record_failure(client_ip, data.email)
        record_admin_audit(
            db,
            action="login_failed",
            admin_email=data.email,
            request=request,
            details={"throttled_for_seconds": wait_seconds} if wait_seconds else {},
        )
        db.commit()
        if wait_seconds is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed login attempts. Try again in {wait_seconds} seconds.",
                headers={"Retry-After": str(wait_seconds)},
            )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")

    login_rate_limiter.record_success(client_ip, data.email)
    token = create_access_token(admin.email)
    csrf_token = generate_csrf_token()
    set_admin_session_cookies(response, token, csrf_token)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.access_token_expire_minutes)

    record_admin_audit(
        db,
        action="login_success",
        admin_email=admin.email,
        request=request,
    )
    db.commit()

    return TokenResponse(
        access_token=token,
        csrf_token=csrf_token,
        expires_at=expires_at,
        email=admin.email,
    )


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    if SESSION_COOKIE_NAME in request.cookies:
        cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME) or ""
        header_csrf = request.headers.get(CSRF_HEADER_NAME) or ""
        if not cookie_csrf or not header_csrf or not hmac.compare_digest(cookie_csrf, header_csrf):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="CSRF validation failed")

    actor_email: str | None = None
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            raw_token = auth_header.split(" ", 1)[1].strip()
    if raw_token:
        try:
            actor_email = decode_access_token(raw_token)
        except HTTPException:
            actor_email = None

    clear_admin_session_cookies(response)
    record_admin_audit(
        db,
        action="logout",
        admin_email=actor_email,
        request=request,
    )
    db.commit()
    return {"status": "logged_out"}


@router.get("/me")
def get_admin_session(
    request: Request,
    response: Response,
    admin: AdminUser = Depends(get_current_admin),
):
    csrf_token = request.cookies.get(CSRF_COOKIE_NAME) or generate_csrf_token()
    if CSRF_COOKIE_NAME not in request.cookies:
        response.set_cookie(
            key=CSRF_COOKIE_NAME,
            value=csrf_token,
            httponly=False,
            secure=settings.app_env.lower() == "production",
            samesite="lax",
            max_age=max(60, settings.access_token_expire_minutes * 60),
            path="/",
        )
    return {
        "email": admin.email,
        "is_active": admin.is_active,
        "authenticated": True,
        "csrf_token": csrf_token,
    }


@router.get("/audit-logs", response_model=list[AdminAuditLogRead])
def list_admin_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: AdminUser = Depends(auth),
):
    return list(
        db.scalars(
            select(AdminAuditLog)
            .order_by(desc(AdminAuditLog.created_at), desc(AdminAuditLog.id))
            .limit(limit)
        ).all()
    )


@router.get("/metrics", response_model=AdminMetrics)
def metrics(db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return get_admin_metrics(db)


# ==========================================
# Event Administration
# ==========================================

@router.get("/events", response_model=EventList)
def all_events(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: str | None = Query(None, alias="status"),
    category_id: int | None = None,
    city: str | None = None,
    district: str | None = None,
    search: str | None = None,
    featured: bool | None = None,
    mode: str | None = None,
    sort: str = Query("-created_at"),
    db: Session = Depends(get_db),
    _: AdminUser = Depends(auth),
):
    items, total = list_events(
        db,
        category_id=category_id,
        city=city,
        district=district,
        search=search,
        status_filter=status_filter,
        featured=featured,
        mode=mode,
        sort=sort,
        limit=page_size,
        offset=(page - 1) * page_size,
        published_only=False,
    )
    pages = (total + page_size - 1) // page_size if total > 0 else 1
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
    }


@router.post("/events", response_model=EventRead, status_code=201)
def add_event(data: EventCreate, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return create_event(db, data)


@router.get("/events/{event_id}", response_model=EventRead)
def get_event_detail(event_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    item = db.get(Event, event_id)
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    return item


@router.put("/events/{event_id}", response_model=EventRead)
def edit_event(event_id: int, data: EventUpdate, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return update_event(db, event_id, data)


@router.delete("/events/{event_id}", status_code=204)
def remove_event(
    event_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(auth),
):
    record_admin_audit(
        db,
        action="delete_event",
        admin_email=admin.email,
        request=request,
        target_type="event",
        target_id=str(event_id),
    )
    delete_event(db, event_id)


@router.patch("/events/{event_id}/publish", response_model=EventRead)
def publish_event(event_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return set_event_status(db, event_id, "published")


@router.patch("/events/{event_id}/reject", response_model=EventRead)
def reject_event(event_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return set_event_status(db, event_id, "rejected")


@router.patch("/events/{event_id}/feature", response_model=EventRead)
def feature_event(
    event_id: int,
    state: bool | None = Query(None, description="Explicit featured state; if omitted, toggles"),
    db: Session = Depends(get_db),
    _: AdminUser = Depends(auth),
):
    return toggle_event_feature(db, event_id, explicit_state=state)


@router.patch("/events/{event_id}/unfeature", response_model=EventRead)
def unfeature_event(event_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return toggle_event_feature(db, event_id, explicit_state=False)


@router.patch("/events/{event_id}/status", response_model=EventRead)
def change_event_status(
    event_id: int,
    target_status: EventStatus = Query(..., alias="status"),
    db: Session = Depends(get_db),
    _: AdminUser = Depends(auth),
):
    return set_event_status(db, event_id, target_status)


@router.post("/events/bulk-action", response_model=BulkEventActionResponse)
def run_bulk_event_action(
    data: BulkEventActionRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(auth),
):
    res = bulk_event_action(db, data.event_ids, data.action, category_id=data.category_id)
    record_admin_audit(
        db,
        action=f"bulk_event_{data.action}",
        admin_email=admin.email,
        request=request,
        target_type="event",
        details={"event_ids": data.event_ids[:50], "succeeded": res["succeeded"]},
    )
    db.commit()
    return res


@router.post("/events/auto-categorize")
def run_auto_categorize(db: Session = Depends(get_db), _: AdminUser = Depends(auth)) -> dict[str, int]:
    return auto_categorize_events(db)


# ==========================================
# Category Administration
# ==========================================

@router.get("/categories", response_model=list[CategoryRead])
def list_admin_categories(db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return db.scalars(select(Category).order_by(Category.name)).all()


@router.post("/categories", response_model=CategoryRead, status_code=201)
def add_category(data: CategoryCreate, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return create_category(db, data)


@router.get("/categories/{category_id}", response_model=CategoryRead)
def get_category_detail(category_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    item = db.get(Category, category_id)
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    return item


@router.put("/categories/{category_id}", response_model=CategoryRead)
def edit_category(category_id: int, data: CategoryUpdate, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return update_category(db, category_id, data)


@router.patch("/categories/{category_id}/deactivate", response_model=CategoryRead)
def deactivate_category(category_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    item = db.get(Category, category_id)
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    item.is_active = not item.is_active
    db.commit()
    db.refresh(item)
    return item


@router.delete("/categories/{category_id}", status_code=204)
def remove_category(
    category_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(auth),
):
    record_admin_audit(
        db,
        action="delete_category",
        admin_email=admin.email,
        request=request,
        target_type="category",
        target_id=str(category_id),
    )
    delete_category(db, category_id)


# ==========================================
# Location Administration
# ==========================================

@router.get("/locations", response_model=list[LocationRead])
def list_admin_locations(db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return db.scalars(select(Location).order_by(Location.city, Location.name)).all()


@router.post("/locations", response_model=LocationRead, status_code=201)
def add_location(data: LocationCreate, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return create_location(db, data)


@router.get("/locations/{location_id}", response_model=LocationRead)
def get_location_detail(location_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    item = db.get(Location, location_id)
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Location not found")
    return item


@router.put("/locations/{location_id}", response_model=LocationRead)
def edit_location(location_id: int, data: LocationUpdate, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    return update_location(db, location_id, data)


@router.patch("/locations/{location_id}/verify", response_model=LocationRead)
def toggle_verify_location(location_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    item = db.get(Location, location_id)
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Location not found")
    item.is_verified_venue = not item.is_verified_venue
    db.commit()
    db.refresh(item)
    return item


@router.patch("/locations/{location_id}/toggle", response_model=LocationRead)
def toggle_active_location(location_id: int, db: Session = Depends(get_db), _: AdminUser = Depends(auth)):
    item = db.get(Location, location_id)
    if not item:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Location not found")
    item.is_active = not item.is_active
    db.commit()
    db.refresh(item)
    return item


@router.delete("/locations/{location_id}", status_code=204)
def remove_location(
    location_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(auth),
):
    record_admin_audit(
        db,
        action="delete_location",
        admin_email=admin.email,
        request=request,
        target_type="location",
        target_id=str(location_id),
    )
    delete_location(db, location_id)
