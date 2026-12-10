from .calendar_slots import Span, source


def apply(command, payload, records, policy, context):
    key = payload.get("slot")
    if not isinstance(key, str) or not key.startswith("XR-"):
        raise ValueError("空档编号不正确")
    index = {row["id"]: row for row in records}
    current = index.get(key)
    seq = payload.get("sequence")
    if type(seq) is not int or seq != (current["sequence"] + 1 if current else 1):
        raise ValueError("变更序列必须连续")
    if command == "revise_opening":
        raw = payload.get("availability")
        if not isinstance(raw, dict) or not {"instrument", "start", "end", "holders", "training", "team"} <= raw.keys():
            raise ValueError("须提交完整机时范围")
        fields = {field: raw[field] for field in ("instrument", "start", "end", "holders", "training", "team")}
        updated = {**fields, "blocked": raw.get("blocked", []), "released": True, "sequence": seq, "id": key}
    elif command == "withdraw_opening" and current and current["released"]:
        why = payload.get("ticket")
        if not isinstance(why, str) or not why.startswith("LAB-"):
            raise ValueError("须关联设备故障单")
        updated = {**current, "sequence": seq, "released": False, "ticket": why}
    else:
        raise ValueError("空档已经撤回或操作无效")
    block, unavailable, _ = source(updated)
    if any(interval.intersect(block) != interval for interval in unavailable):
        raise ValueError("清洗区间必须包含在空档内")
    if updated["released"]:
        for row in records:
            if row["id"] == key or row.get("instrument") != updated["instrument"] or not row.get("released"):
                continue
            if block.intersect(Span.parse(row["start"], row["end"])):
                raise ValueError("同一设备上的发布时段重叠")
    return {"changes": [updated], "response": {"slot": key, "sequence": seq, "published": updated["released"]}}
