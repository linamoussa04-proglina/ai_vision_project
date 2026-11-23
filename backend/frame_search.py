"""Search retained frame metadata within a caller-authorized session scope."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Frame, FrameObject


MAX_SEARCH_RESULTS = 100


@dataclass(frozen=True)
class FrameSearchResult:
    frame_id: str
    session_id: str
    captured_at: datetime | None
    ocr_text: str | None
    object_labels: tuple[str, ...]
    width: int | None
    height: int | None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def search_frames(
    db: Session,
    *,
    authorized_session_ids: Collection[str],
    session_id: str | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    ocr_query: str | None = None,
    object_label: str | None = None,
    limit: int = 50,
    clock: Callable[[], datetime] = _utc_now,
) -> list[FrameSearchResult]:
    """Return up to 100 matching frames, newest first.

    The caller must establish authorization and supply the permitted session IDs.
    The optional session_id narrows that scope. All supplied filters are combined
    with AND. Start and end are inclusive, timezone-aware capture timestamps.
    OCR and object filters are literal case-insensitive substrings. Object labels
    are distinct in detection order, restricted to matches when filtering by label.
    The caller owns the database session and its transaction.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_SEARCH_RESULTS:
        raise ValueError(f"Search limit must be an integer from 1 to {MAX_SEARCH_RESULTS}")
    start = _as_utc(start_at, "start_at") if start_at is not None else None
    end = _as_utc(end_at, "end_at") if end_at is not None else None
    if start is not None and end is not None and start > end:
        raise ValueError("start_at must be on or before end_at")
    ocr_query = _query_text(ocr_query, "OCR query")
    object_label = _query_text(object_label, "Object label query")
    scope = _session_scope(authorized_session_ids, session_id)
    if not scope:
        return []

    now = _as_utc(clock(), "Search clock")
    frames = select(
        Frame.id.label("frame_id"), Frame.session_id, Frame.captured_at,
        Frame.ocr_text, Frame.width, Frame.height,
    ).where(Frame.session_id.in_(scope), Frame.expires_at > now)
    # The capture column stores naive UTC. The expiry column is timezone-aware.
    if start is not None:
        frames = frames.where(Frame.captured_at >= start.replace(tzinfo=None))
    if end is not None:
        frames = frames.where(Frame.captured_at <= end.replace(tzinfo=None))

    with db.no_autoflush:
        sqlite_casefold = (ocr_query is not None or object_label is not None) and (
            db.get_bind(mapper=Frame).dialect.name == "sqlite"
        )
        if sqlite_casefold:
            # SQLite's built-in case-insensitive comparison only covers ASCII.
            connection = db.connection(bind_arguments={"mapper": Frame}).connection.driver_connection
            connection.create_function("frame_search_casefold", 1, _casefold, deterministic=True)
        if ocr_query is not None:
            frames = frames.where(_contains(Frame.ocr_text, ocr_query, sqlite_casefold))

        object_match = None
        if object_label is not None:
            object_match = _contains(FrameObject.label, object_label, sqlite_casefold)
            frames = frames.where(select(FrameObject.frame_id).where(
                FrameObject.frame_id == Frame.id, object_match,
            ).exists())

        selected = frames.order_by(Frame.captured_at.desc().nulls_last(), Frame.id.desc()).limit(limit).cte()
        labels = select(
            FrameObject.frame_id, FrameObject.label,
            func.min(FrameObject.detection_index).label("first_detection"),
        ).join(selected, selected.c.frame_id == FrameObject.frame_id).group_by(FrameObject.frame_id, FrameObject.label)
        if object_match is not None:
            labels = labels.where(object_match)
        labels = labels.subquery()
        statement = select(selected, labels.c.label.label("object_label")).select_from(
            selected.outerjoin(labels, labels.c.frame_id == selected.c.frame_id)
        ).order_by(selected.c.captured_at.desc().nulls_last(), selected.c.frame_id.desc(), labels.c.first_detection)

        matches = {}
        with db.execute(statement.execution_options(yield_per=MAX_SEARCH_RESULTS)) as rows:
            for row in rows:
                _, object_labels = matches.setdefault(row.frame_id, (row, {}))
                if row.object_label is not None:
                    object_labels.setdefault(row.object_label.casefold(), row.object_label)

    return [
        FrameSearchResult(
            row.frame_id, row.session_id, _capture_time(row.captured_at), row.ocr_text,
            tuple(labels_by_name.values()), row.width, row.height,
        )
        for row, labels_by_name in matches.values()
    ]


def _session_scope(authorized_session_ids: Collection[str], session_id: str | None) -> frozenset[str]:
    if (
        not isinstance(authorized_session_ids, Collection)
        or isinstance(authorized_session_ids, (str, bytes))
        or any(not isinstance(value, str) or not value or "\0" in value for value in authorized_session_ids)
    ):
        raise ValueError("Authorized session IDs must be a collection of nonempty strings")
    scope = frozenset(authorized_session_ids)
    if session_id is None:
        return scope
    if not isinstance(session_id, str) or not session_id or "\0" in session_id:
        raise ValueError("Session ID must be a nonempty string")
    return scope.intersection((session_id,))


def _as_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _capture_time(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _query_text(query: str | None, name: str) -> str | None:
    if query is None:
        return None
    if not isinstance(query, str) or not query.strip() or "\0" in query:
        raise ValueError(f"{name} must be nonempty text")
    return query.strip()


def _contains(column, query: str, sqlite_casefold: bool):
    if sqlite_casefold:
        return func.frame_search_casefold(column).contains(query.casefold(), autoescape=True)
    return column.icontains(query, autoescape=True)


def _casefold(value: str | None) -> str | None:
    return value.casefold() if value is not None else None
