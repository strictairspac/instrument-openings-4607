from app import handover
from app.errors import Conflict
from app.inventory import change_number
from app.jsoncodec import integer
from app.releases import active


def _is_published(row):
    """该条变更的内容是否就是当前线上快照里的那一版。"""
    return (row["released_id"] is not None and row["released_sequence"] == row["sequence"]
            and row["released_body"] == row["body"])


def changes_page(db, after, ceiling=None, limit=25):
    cursor = integer(after, "after")
    limit = integer(limit, "limit", 1, 100)
    head = change_number(db)
    ceiling = head if ceiling is None else integer(ceiling, "ceiling")
    if cursor > ceiling or ceiling > head:
        raise Conflict("Change cursor does not belong to this draft")
    published = active(db)
    events = db.execute(
        "SELECT c.change_no, c.document_id, c.sequence, c.withdrawn, c.body, "
        "r.document_id AS released_id, r.sequence AS released_sequence, r.body AS released_body "
        "FROM changes AS c LEFT JOIN release_documents AS r "
        "ON r.generation=? AND r.document_id=c.document_id "
        "WHERE c.change_no>? AND c.change_no<=? ORDER BY c.change_no LIMIT ?",
        (published["generation"] if published else 0, cursor, ceiling, limit + 1),
    ).fetchall()
    page = [{"change": row["change_no"], "id": row["document_id"], "sequence": row["sequence"],
             "withdrawn": bool(row["withdrawn"]), "after_publication": not _is_published(row)}
            for row in events[:limit]]
    # Every page carries the whole-shift handover slip for the same published snapshot.
    slip = handover.receipt(db, published)
    return {"changes": page, "after": page[-1]["change"] if page else cursor,
            "ceiling": ceiling, "has_more": len(events) > limit,
            "published_generation": published["generation"] if published else 0,
            "handover": slip, "交接单": slip}
