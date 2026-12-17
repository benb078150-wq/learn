"""Whitelist declarative predicate evaluator for flows/*.json (fix-2026-12 Batch 2 / Disease 1).

Makes `config/flows/*.json` the SINGLE SOURCE OF TRUTH for transition & branch conditions:
- Zero `eval()` / zero arbitrary code execution — strictly bounded to `SUPPORTED_PREDICATE_OPS`.
- Every predicate is pure, deterministic, statically schema-checked by `check_flow_graph.py`,
  and directly evaluated by `core/gate.py` during `TransitionGate.try_advance()`.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from .clock import TZ_SHANGHAI, today_ymd
from .events import EventRecord

SUPPORTED_PREDICATE_OPS = frozenset({
    "all",
    "any",
    "not",
    "event_exists",
    "event_payload_match",
    "event_count_where",
    "consecutive_tail_count",
    "count_since_last_reset",
    "elapsed_days_gte",
    "no_open_linked_stuck",
    "forbidden_keys_absent",
    "field_in_range",
    "len_gte",
    "all_keys_true",
})

VALID_CMPS = frozenset({"==", "!=", ">=", "<=", ">", "<", "in", "nonempty", "bool", "today"})


def _parse_date(val: str) -> date:
    s = str(val or "").strip()
    if len(s) >= 10:
        return date.fromisoformat(s[:10])
    raise ValueError(f"非法日期字符串: {val!r}")


def _is_nonempty(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    if isinstance(val, (list, dict, tuple, set)):
        return len(val) > 0
    return True


def validate_predicate_schema(pred: dict, known_event_types: set[str], *, context: str = "") -> list[str]:
    """Static validation run by `check_flow_graph.py` on every JSON predicate."""
    errs: list[str] = []
    if not isinstance(pred, dict):
        return [f"[Predicate非法] {context}: predicate 必须是对象"]
    op = pred.get("op")
    if op not in SUPPORTED_PREDICATE_OPS:
        return [f"[Predicate未注册算子] {context}: op={op!r} 不在白名单 {sorted(SUPPORTED_PREDICATE_OPS)}"]

    def _chk_ev(key: str) -> None:
        et = pred.get(key)
        if not isinstance(et, str) or not et.strip():
            errs.append(f"[Predicate缺事件] {context} ({op}): 缺少 {key}")
        elif known_event_types and et not in known_event_types:
            errs.append(f"[Predicate引用未知事件] {context} ({op}): {key}={et!r} 无生产者")

    if op in ("all", "any", "not"):
        subs = pred.get("predicates")
        if not isinstance(subs, list) or not subs:
            errs.append(f"[Predicate缺子项] {context} ({op}): predicates 必须是非空数组")
        else:
            for idx, sub in enumerate(subs):
                errs.extend(validate_predicate_schema(sub, known_event_types, context=f"{context}.{op}[{idx}]"))
    elif op == "event_exists":
        _chk_ev("event_type")
    elif op == "event_payload_match":
        _chk_ev("event_type")
        if not pred.get("field"):
            errs.append(f"[Predicate缺字段] {context} ({op}): 缺少 field")
        if pred.get("cmp") not in VALID_CMPS:
            errs.append(f"[Predicate非法比较符] {context} ({op}): cmp={pred.get('cmp')!r}")
    elif op == "event_count_where":
        _chk_ev("event_type")
        if int(pred.get("min_count", 0)) < 1:
            errs.append(f"[Predicate参数非法] {context} ({op}): min_count 必须 >= 1")
    elif op == "consecutive_tail_count":
        _chk_ev("event_type")
        if not pred.get("field") or int(pred.get("min_count", 0)) < 1:
            errs.append(f"[Predicate参数非法] {context} ({op}): 缺少 field 或 min_count < 1")
    elif op == "count_since_last_reset":
        _chk_ev("event_type")
        for req_k in ("field", "count_value", "reset_value", "reset_consecutive", "min_count"):
            if req_k not in pred:
                errs.append(f"[Predicate参数缺失] {context} ({op}): 缺少 {req_k}")
    elif op == "elapsed_days_gte":
        _chk_ev("from_event_type")
        _chk_ev("to_event_type")
        if "min_days" not in pred:
            errs.append(f"[Predicate参数缺失] {context} ({op}): 缺少 min_days")
    elif op == "no_open_linked_stuck":
        pass
    elif op == "forbidden_keys_absent":
        _chk_ev("event_type")
        if not isinstance(pred.get("keys"), list) or not pred["keys"]:
            errs.append(f"[Predicate参数缺失] {context} ({op}): keys 必须是非空数组")
    elif op == "field_in_range":
        _chk_ev("event_type")
        if not pred.get("field") or ("min" not in pred and "max" not in pred):
            errs.append(f"[Predicate参数缺失] {context} ({op}): 缺少 field 或 min/max")
    elif op == "len_gte":
        _chk_ev("event_type")
        if not pred.get("field") or "min_len" not in pred:
            errs.append(f"[Predicate参数缺失] {context} ({op}): 缺少 field 或 min_len")
    elif op == "all_keys_true":
        _chk_ev("event_type")
        if not pred.get("field") or not isinstance(pred.get("keys"), list) or not pred["keys"]:
            errs.append(f"[Predicate参数缺失] {context} ({op}): 缺少 field 或 keys")
    return errs


def evaluate_predicate(
    pred: dict,
    *,
    ev_by_type: dict[str, list[EventRecord]],
    entity_id: str,
    all_events_loader=None,
) -> tuple[bool, str]:
    """Evaluate a declarative predicate against entity events (and optional cross-entity loader).

    Returns `(passed: bool, detail: str)`.
    """
    op = pred["op"]

    if op == "all":
        details: list[str] = []
        for sub in pred["predicates"]:
            ok, msg = evaluate_predicate(sub, ev_by_type=ev_by_type, entity_id=entity_id, all_events_loader=all_events_loader)
            details.append(msg)
            if not ok:
                return False, f"all失败({msg})"
        return True, f"all通过({len(details)}项)"

    if op == "any":
        details = []
        for sub in pred["predicates"]:
            ok, msg = evaluate_predicate(sub, ev_by_type=ev_by_type, entity_id=entity_id, all_events_loader=all_events_loader)
            if ok:
                return True, f"any通过({msg})"
            details.append(msg)
        return False, f"any全部未过({'; '.join(details)})"

    if op == "not":
        # 2026-12-14 ④修法：V6→V2 需表达“已不是钉子户”（fail_since_graduation < 3，
        # 即 count_since_last_reset 计数臂为假）。语义：全部子谓词皆假时为真。
        details = []
        for sub in pred["predicates"]:
            ok, msg = evaluate_predicate(sub, ev_by_type=ev_by_type, entity_id=entity_id, all_events_loader=all_events_loader)
            details.append(msg)
            if ok:
                return False, f"not失败({msg})"
        return True, f"not通过({'; '.join(details)})"

    if op == "event_exists":
        et = pred["event_type"]
        hits = ev_by_type.get(et, [])
        return (len(hits) > 0), f"{et}:count={len(hits)}"

    if op == "event_payload_match":
        et = pred["event_type"]
        field = pred["field"]
        cmp_op = pred["cmp"]
        target = pred.get("value")
        hits = ev_by_type.get(et, [])
        if not hits:
            return False, f"缺少事件 {et}"
        val = hits[-1].payload.get(field)
        if cmp_op == "nonempty":
            ok = _is_nonempty(val)
        elif cmp_op == "today":
            # 2026-12-11 单子修法：日期字段必须等于今天（Asia/Shanghai），
            # 昨天的凭证不算数。值非法/缺失时判不过，不静默放行。
            try:
                ok = _parse_date(val).isoformat() == today_ymd()
            except (ValueError, TypeError, AttributeError):
                ok = False
        elif cmp_op == "bool":
            ok = bool(val) is bool(target)
        elif cmp_op == "==":
            ok = val == target
        elif cmp_op == "!=":
            ok = val != target
        elif cmp_op == "in":
            ok = val in (target or [])
        elif cmp_op in (">=", "<=", ">", "<"):
            if val is None:
                ok = False
            else:
                fval, ftgt = float(val), float(target)
                ok = (
                    (fval >= ftgt) if cmp_op == ">=" else
                    (fval <= ftgt) if cmp_op == "<=" else
                    (fval > ftgt) if cmp_op == ">" else
                    (fval < ftgt)
                )
        else:
            ok = False
        return ok, f"{et}.{field}({val!r}) {cmp_op} {target!r} => {ok}"

    if op == "event_count_where":
        et = pred["event_type"]
        where = pred.get("where") or {}
        nonempty_fields = pred.get("nonempty_fields") or []
        min_count = int(pred["min_count"])
        cnt = 0
        for ev in ev_by_type.get(et, []):
            p = ev.payload
            if all(p.get(k) == v for k, v in where.items()) and all(_is_nonempty(p.get(f)) for f in nonempty_fields):
                cnt += 1
        return (cnt >= min_count), f"{et} 满足条件计数 {cnt}/{min_count}"

    if op == "consecutive_tail_count":
        et = pred["event_type"]
        field = pred["field"]
        target = pred["value"]
        min_count = int(pred["min_count"])
        hits = ev_by_type.get(et, [])
        streak = 0
        for ev in reversed(hits):
            if ev.payload.get(field) == target:
                streak += 1
            else:
                break
        return (streak >= min_count), f"{et}.{field}=={target!r} 尾部连胜 {streak}/{min_count}"

    if op == "count_since_last_reset":
        et = pred["event_type"]
        field = pred["field"]
        cval = pred["count_value"]
        rval = pred["reset_value"]
        rconsec = int(pred["reset_consecutive"])
        min_count = int(pred["min_count"])
        consec_r = 0
        cnt = 0
        for ev in ev_by_type.get(et, []):
            v = ev.payload.get(field)
            if v == rval:
                consec_r += 1
                if consec_r >= rconsec:
                    cnt = 0
            else:
                consec_r = 0
                if v == cval:
                    cnt += 1
        return (cnt >= min_count), f"{et}.{field} 重置后累计 {cnt}/{min_count}"

    if op == "elapsed_days_gte":
        from_et = pred["from_event_type"]
        to_et = pred["to_event_type"]
        min_days = int(pred["min_days"])
        from_field = pred.get("from_field", "created_at")
        from_hits = ev_by_type.get(from_et, [])
        to_hits = ev_by_type.get(to_et, [])
        if not from_hits or not to_hits:
            return False, f"缺少时间差事件 ({from_et}={len(from_hits)}, {to_et}={len(to_hits)})"
        d_from = _parse_date(from_hits[0].payload.get(from_field) or from_hits[0].ts)
        d_to = _parse_date(to_hits[-1].ts)
        diff = (d_to - d_from).days
        return (diff >= min_days), f"间隔 {diff} 天 (要求 >={min_days} 天)"

    if op == "no_open_linked_stuck":
        if all_events_loader is None:
            return True, "no_open_linked_stuck(无跨流加载器，默认0)"
        kp_id = entity_id
        latest_status: dict[str, str] = {}
        for ev in all_events_loader():
            if ev.event_type == "stuck.upserted" and ev.payload.get("kp_id") == kp_id:
                latest_status[ev.payload["id"]] = str(ev.payload.get("status", "open"))
        open_ids = [sid for sid, st in latest_status.items() if st not in ("closed", "downgraded")]
        return (len(open_ids) == 0), f"关联未关卡点数={len(open_ids)}"

    if op == "forbidden_keys_absent":
        et = pred["event_type"]
        keys = set(pred["keys"])
        hits = ev_by_type.get(et, [])
        if not hits:
            return False, f"缺少事件 {et}"
        leaked = sorted(set(hits[-1].payload.keys()) & keys)
        return (len(leaked) == 0), f"{et} 禁用键检查 leaked={leaked}"

    if op == "field_in_range":
        et = pred["event_type"]
        field = pred["field"]
        hits = ev_by_type.get(et, [])
        if not hits:
            return False, f"缺少事件 {et}"
        val = hits[-1].payload.get(field)
        if val is None:
            return False, f"{et}.{field} 为空"
        num = float(val)
        lo = pred.get("min")
        hi = pred.get("max")
        ok = True
        if lo is not None and num < float(lo):
            ok = False
        if hi is not None and num > float(hi):
            ok = False
        return ok, f"{et}.{field}={num} in [{lo},{hi}] => {ok}"

    if op == "len_gte":
        et = pred["event_type"]
        field = pred["field"]
        min_len = int(pred["min_len"])
        hits = ev_by_type.get(et, [])
        if not hits:
            return False, f"缺少事件 {et}"
        val = hits[-1].payload.get(field)
        length = len(val) if isinstance(val, (list, dict, str, tuple, set)) else 0
        return (length >= min_len), f"len({et}.{field})={length}/{min_len}"

    if op == "all_keys_true":
        et = pred["event_type"]
        field = pred["field"]
        keys = pred["keys"]
        hits = ev_by_type.get(et, [])
        if not hits:
            return False, f"缺少事件 {et}"
        obj = hits[-1].payload.get(field)
        if not isinstance(obj, dict):
            return False, f"{et}.{field} 不是字典"
        failed = [k for k in keys if not bool(obj.get(k))]
        return (len(failed) == 0), f"{et}.{field} 未过项={failed}"

    return False, f"未知算子 {op!r}"
