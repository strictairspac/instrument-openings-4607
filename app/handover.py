"""班次交接单：按组核对未上线空档、给出先补组建议并支持按组一次补登。

业务口径（与交接场景一致）：

- 一张空档单如果最后一次登记的内容不在当前线上发布快照里，就是“待补单”。
- 同一张单改过几次以最后一次登记为准；已撤回的单既不计单数也不占机时。
- 待补单数、待补分钟按组列出；交班前只够补一个组，该组的单一次发布办齐。
- 先补组按“能追回的机时最多”优先；追回机时相同时再选“推迟场数最少”的组。
  另一个组承担推迟场数（几张实验被推迟）与搁置分钟（这些单占用的机时）。
- 两组都补齐后，交接单写明“本班已无待补单”。

一致性：

- 交接单只读取同一事务内的线上发布快照和草稿头，组别、单数、分钟与建议全部
  由同一次读取得出，并附 generation / snapshot / 回执校验和，供逐页复核。
- 补登走发布事务与幂等回执：同键重试读回原回执，不重复发布、不重复计入机时。

性能：

- 组别与机时在导入时落到 ticket_facts 事实表；翻页只需一次 5000 行规模的
  索引连接，不再逐条解析 JSON 记录体。
"""

from app.errors import BusinessError
from app.jsoncodec import digest, load

# 记录里可能承载“组”的字段。team 是既有域字段，放在最后兼容历史来件。
GROUP_FIELDS = ("group", "组", "team", "班组")
# 记录里可能直接承载机时的字段；没有时按 start/end 计算。
MINUTE_FIELDS = ("minutes", "minute", "duration", "时长")

CLEAR_MESSAGE = "本班已无待补单"
TITLE = "班次交接单"


# ---- 单据事实抽取 ---------------------------------------------------------

def ticket_group(record):
    """返回记录所属组；没有组标记时返回空串（这类记录不进入交接账）。"""
    if type(record) is not dict:
        return ""
    for field in GROUP_FIELDS:
        value = record.get(field)
        if isinstance(value, str):
            label = value.strip()
            if 0 < len(label) <= 40:
                return label
    return ""


def ticket_minutes(record):
    """返回一张单占用的分钟数；显式机时优先，否则取空档起止差。"""
    if type(record) is not dict:
        return 0
    for field in MINUTE_FIELDS:
        value = record.get(field)
        if type(value) is int and 0 <= value <= 10080:
            return value
    begin, end = record.get("start"), record.get("end")
    if type(begin) is int and type(end) is int and 0 <= begin < end <= 10080:
        return end - begin
    return 0


def ticket_facts(record):
    return ticket_group(record), ticket_minutes(record)


def set_document_facts(db, document_id, record, withdrawn):
    """导入后维护草稿头的组别/机时事实。

    撤回来件通常不带记录体；此时保留旧事实，由 documents.withdrawn 排除，
    避免把“撤回”误当作“该组少了一张有效单”。
    """
    if withdrawn:
        return
    group, minutes = ticket_facts(record)
    if not group:
        return
    db.execute(
        "INSERT INTO ticket_facts(document_id,grp,minutes) VALUES (?,?,?) "
        "ON CONFLICT(document_id) DO UPDATE SET grp=excluded.grp,minutes=excluded.minutes",
        (document_id, group, minutes),
    )


def ensure_facts(db):
    """补齐没有事实行的历史单据（版本升级或旧数据写入后调用一次）。"""
    rows = db.execute(
        "SELECT d.id,d.body FROM documents AS d "
        "LEFT JOIN ticket_facts AS f ON f.document_id=d.id WHERE f.document_id IS NULL"
    ).fetchall()
    for row in rows:
        try:
            body = load(row["body"])
        except BusinessError:
            continue
        group, minutes = ticket_facts(body)
        if not group:
            continue
        db.execute("INSERT OR REPLACE INTO ticket_facts(document_id,grp,minutes) VALUES (?,?,?)",
                   (row["id"], group, minutes))


# ---- 线上快照比较 ----------------------------------------------------------

PENDING = "r.document_id IS NULL OR r.sequence<>d.sequence OR r.body<>d.body"


def pending_by_group(db, generation):
    """按组汇总草稿头里最后一次登记仍未进入线上快照的有效单。

    返回按组名排序的 [(组名, 待补单数, 待补分钟)]。只要有有效单的组都会列出，
    已补齐的组以 0 呈现，便于交接单逐组写明“已无待补单”。
    """
    rows = db.execute(
        "SELECT f.grp AS grp, "
        f"SUM(CASE WHEN {PENDING} THEN 1 ELSE 0 END) AS pending, "
        f"SUM(CASE WHEN {PENDING} THEN f.minutes ELSE 0 END) AS minutes "
        "FROM documents AS d "
        "JOIN ticket_facts AS f ON f.document_id=d.id "
        "LEFT JOIN release_documents AS r ON r.generation=? AND r.document_id=d.id "
        "WHERE d.withdrawn=0 AND f.grp<>'' GROUP BY f.grp ORDER BY f.grp",
        (generation,),
    ).fetchall()
    return [(row["grp"], int(row["pending"]), int(row["minutes"])) for row in rows]


def pending_document_ids(db, group, generation):
    """某组与线上快照仍然不一致的单据（含草稿里已撤回但线上还在的）。

    补登按这个集合一次办齐该组；交接账里的单数/分钟只统计其中仍有效的单。
    """
    rows = db.execute(
        "SELECT d.id FROM documents AS d JOIN ticket_facts AS f ON f.document_id=d.id "
        "LEFT JOIN release_documents AS r ON r.generation=? AND r.document_id=d.id "
        f"WHERE f.grp=? AND ({PENDING}) ORDER BY d.id",
        (generation, group),
    ).fetchall()
    return [row["id"] for row in rows]


def group_status(db, group, generation):
    """补登前的拆分：有效待补单与撤回单各是哪些。"""
    ids = pending_document_ids(db, group, generation)
    effective, withdrawn = [], []
    for key in ids:
        row = db.execute("SELECT withdrawn,body FROM documents WHERE id=?", (key,)).fetchone()
        if bool(row["withdrawn"]):
            withdrawn.append(key)
        else:
            effective.append(key)
    return effective, withdrawn


# ---- 建议裁决 -------------------------------------------------------------

def advise(groups):
    """从待补汇总里选先补组，并给出另一组要承担的推迟场数与搁置分钟。

    groups: {组名: (待补单数, 待补分钟)}。机房优先多追回机时，机时相同再让
    实验室少推迟几场实验；两者都相同时按组名稳定排序。
    """
    pending = {group: (count, minutes) for group, (count, minutes) in groups.items() if count > 0}
    if not pending:
        return {"先补组": None, "推迟场数": 0, "搁置分钟": 0, "cleared": True,
                "message": CLEAR_MESSAGE}
    best = None
    for group, (count, minutes) in pending.items():
        deferred_count = sum(count for other, (count, _) in pending.items() if other != group)
        deferred_minutes = sum(value for other, (_, value) in pending.items() if other != group)
        rank = (-minutes, deferred_count, deferred_minutes, group)
        if best is None or rank < best[0]:
            best = (rank, group, deferred_count, deferred_minutes)
    _, group, deferred_count, deferred_minutes = best
    message = f"先补{group}；另一组推迟{deferred_count}场、搁置{deferred_minutes}分钟。"
    if deferred_count == 0:
        message = f"只剩{group}待补；一次补登即可清空本班待补单。"
    return {"先补组": group, "推迟场数": deferred_count, "搁置分钟": deferred_minutes,
            "cleared": False, "message": message}


# ---- 交接单 ---------------------------------------------------------------

RECEIPT_KEYS = ("generation", "snapshot", "待补单数", "待补分钟", "先补组", "推迟场数",
                "搁置分钟", "本班已无待补单")


def _receipt_checksum(body):
    return digest({key: body[key] for key in RECEIPT_KEYS})


def verify_receipt(body):
    """重算回执校验和；字段被改动或缺失即视为无效回执。"""
    if type(body) is not dict:
        raise BusinessError("交接单必须是 JSON 对象")
    for key in RECEIPT_KEYS:
        if key not in body:
            raise BusinessError("交接单缺少字段: " + key)
    if body.get("receipt_checksum") != _receipt_checksum(body):
        raise BusinessError("交接单校验和不符")
    return body


def receipt(db, release):
    """基于给定线上发布（同一事务内读取）生成整班交接单。"""
    generation = release["generation"] if release else 0
    snapshot = release["checksum"] if release else ""
    rows = pending_by_group(db, generation)
    counts = {group: count for group, count, _ in rows}
    minutes = {group: value for group, _, value in rows}
    decision = advise({group: (count, value) for group, count, value in rows})
    total = sum(counts.values())
    body = {
        "title": TITLE,
        "generation": generation,
        "snapshot": snapshot,
        "待补单数": counts,
        "待补分钟": minutes,
        "待补合计": {"单数": total, "分钟": sum(minutes.values())},
        "先补组": decision["先补组"],
        "推迟场数": decision["推迟场数"],
        "搁置分钟": decision["搁置分钟"],
        "本班已无待补单": bool(decision["cleared"]),
        "message": decision["message"],
        "说明": decision["message"],
        "groups": [{"组": group, "group": group, "待补单数": count,
                    "待补分钟": value, "pending_tickets": count, "pending_minutes": value}
                   for group, count, value in rows],
        # 英文别名，便于程序化调用与既有 JSON 风格一致。
        "pending_tickets": counts,
        "pending_minutes": minutes,
        "first_group": decision["先补组"],
        "postponed_experiments": decision["推迟场数"],
        "shelved_minutes": decision["搁置分钟"],
        "cleared": bool(decision["cleared"]),
    }
    body["receipt_checksum"] = _receipt_checksum(body)
    return body


def validate_group(body):
    group = body.get("group")
    if not isinstance(group, str) or not group.strip() or len(group) > 40:
        raise BusinessError("补登必须指定有效组名")
    return group.strip()
