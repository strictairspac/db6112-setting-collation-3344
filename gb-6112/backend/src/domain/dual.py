"""双库共用改号单的纯领域规则。

本模块不依赖 FastAPI/SQLAlchemy，便于在无数据库环境下直接单测。核心不变量：

* 同一张改号单的最终票号必须同时通过主库、备用库的判重规则；
* 两套规则分别给出等价类（二分图左右节点），每张票是一条边；
* 能保留不改的票集合就是二分图匹配，因此最少改号数 = 票数 - 最大匹配数；
* 每一边的试写进度、规则版本和证据摘要独立保存，可序列化后断点恢复；
* 任一边规则版本变化只作废该边的旧结论，另一边已验结果保持有效；
* 两边都针对同一 ``order_hash`` 验讫后才允许生成交接单。
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import time
import unicodedata
from dataclasses import asdict, is_dataclass
from typing import Any, Callable, Iterable

PRIMARY = "primary"
STANDBY = "standby"
#: 兼容可能的命名/中文界面。
SIDE_ALIASES = {
    "primary": PRIMARY,
    "main": PRIMARY,
    "master": PRIMARY,
    "leader": PRIMARY,
    "主": PRIMARY,
    "主库": PRIMARY,
    "主数据库": PRIMARY,
    "primary_db": PRIMARY,
    "primary-db": PRIMARY,
    "standby": STANDBY,
    "backup": STANDBY,
    "secondary": STANDBY,
    "replica": STANDBY,
    "follower": STANDBY,
    "备": STANDBY,
    "备库": STANDBY,
    "备用库": STANDBY,
    "备用数据库": STANDBY,
    "副库": STANDBY,
    "standby_db": STANDBY,
    "standby-db": STANDBY,
}
SIDES = (PRIMARY, STANDBY)
BACKUP = STANDBY
PRIMARY_SIDE = PRIMARY
STANDBY_SIDE = STANDBY
BACKUP_SIDE = STANDBY
SIDE_LABELS = {PRIMARY: "主库", STANDBY: "备用库"}

PENDING = "pending"
VERIFYING = "verifying"
VERIFIED = "verified"
INTERRUPTED = "interrupted"
FAILED = "failed"
STALE = "stale"
BUDGET_HOLD = "budget_hold"
PLANNED = "planned"
PARTIALLY_VERIFIED = "partially_verified"

KEPT_ACTION = "保留"
PENDING_BUDGET_ACTION = "待改号预算"
PENDING_TRIAL_ACTION = "待双库试写"
DUAL_VERIFIED_ACTION = "双库已验"


class DualOrderError(ValueError):
    """改号单状态或输入不合法。"""


class BudgetExceeded(DualOrderError):
    """最少改号张数超过额度。"""


class TrialInterrupted(RuntimeError):
    """模拟或接收一边试写中断；已推进度应已持久化。"""


class VerificationFailed(DualOrderError):
    """某一边实际试写拒绝了改号单。"""


class HandoffBlocked(DualOrderError):
    """尚不满足两边同单验讫的交接条件。"""


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def normalize_side(side: Any) -> str:
    if isinstance(side, str):
        raw = side.strip()
        if raw in SIDE_ALIASES:
            return SIDE_ALIASES[raw]
        folded = raw.lower().replace(" ", "_")
        if folded in SIDE_ALIASES:
            return SIDE_ALIASES[folded]
        if folded in {"主库".lower(), "备用库".lower()}:  # pragma: no cover - defensive
            return SIDE_ALIASES[raw]
    raise DualOrderError(f"未知验号边：{side!r}；应为 primary/standby 或 主库/备用库")


def ticket_field(ticket: Any, name: str, default: Any = None) -> Any:
    if is_dataclass(ticket):
        return getattr(ticket, name, default)
    if isinstance(ticket, dict):
        return ticket.get(name, default)
    return getattr(ticket, name, default)


def serialize_ticket(ticket: Any) -> dict[str, Any]:
    if is_dataclass(ticket):
        return asdict(ticket)
    if isinstance(ticket, dict):
        return {key: ticket[key] for key in ("id", "workshop", "code", "serial") if key in ticket}
    return {
        "id": ticket.id,
        "workshop": ticket.workshop,
        "code": ticket.code,
        "serial": ticket.serial,
    }


def priority_key(ticket: Any) -> tuple[int, str]:
    serial = ticket_field(ticket, "serial", 0)
    ticket_id = ticket_field(ticket, "id", "")
    return (int(serial), str(ticket_id))


def collation_key(collation: str | None, code: Any) -> str:
    """近似常见 MySQL utf8mb4 排序规则的相等键。

    真实验收仍以 MySQL 唯一索引试写为准；这里只用于无数据库环境下生成计划。
    """
    text = str(code)
    name = (collation or "").lower()
    if "bin" in name or name.endswith("_cs") and "ci" not in name:
        return text
    # 0900 排序规则默认 NO PAD；老 PAD SPACE 规则比较时忽略尾部空格。
    if "0900" not in name and ("general_ci" in name or "unicode_ci" in name):
        text = text.rstrip(" ")
    accent_sensitive = "_as_" in name or name.endswith("_as_cs")
    case_sensitive = name.endswith("_cs")
    if not accent_sensitive:
        normalized = unicodedata.normalize("NFD", text)
        text = "".join(ch for ch in normalized if unicodedata.combining(ch) == 0)
        text = unicodedata.normalize("NFC", text)
    if not case_sensitive:
        text = text.casefold()
    return text


def _rule_arity(rule: Callable[..., Any]) -> int | None:
    try:
        signature = inspect.signature(rule)
    except (TypeError, ValueError):
        return None
    positional = [
        p for p in signature.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional)


def rule_value(ticket: Any, rule: Any) -> Any:
    """把多种规则表达归一为可哈希的判重键。"""
    if rule is None:
        return collation_key("utf8mb4_0900_ai_ci", ticket_field(ticket, "code"))
    if isinstance(rule, str):
        return collation_key(rule, ticket_field(ticket, "code"))
    if isinstance(rule, dict):
        ticket_id = ticket_field(ticket, "id")
        if ticket_id in rule:
            return rule[ticket_id]
        raise DualOrderError(f"规则映射缺少工票 {ticket_id}")
    if isinstance(rule, (list, tuple, set, frozenset)):
        # 规则也可以直接是 {ticket_id: group} 映射的有序二元组。
        mapping = dict(rule)
        return mapping[ticket_field(ticket, "id")]
    if hasattr(rule, "group_key"):
        return rule.group_key(ticket)
    if hasattr(rule, "equivalence_key"):
        return rule.equivalence_key(ticket)
    if hasattr(rule, "key"):
        return rule.key(ticket_field(ticket, "code"))
    if callable(rule):
        arity = _rule_arity(rule)
        if arity is not None and arity >= 2:
            return rule(ticket_field(ticket, "workshop"), ticket_field(ticket, "code"))
        return rule(ticket)
    raise DualOrderError(f"不支持的判重规则：{rule!r}")


def group_maps(
    tickets: Iterable[Any],
    primary_rule: Any = None,
    standby_rule: Any = None,
) -> dict[str, dict[str, tuple[str, Any]]]:
    """返回两边的 ``ticket_id -> (workshop, rule_key)``。"""
    result: dict[str, dict[str, tuple[str, Any]]] = {PRIMARY: {}, STANDBY: {}}
    for ticket in tickets:
        ticket_id = str(ticket_field(ticket, "id"))
        workshop = str(ticket_field(ticket, "workshop"))
        for side, rule in ((PRIMARY, primary_rule), (STANDBY, standby_rule)):
            result[side][ticket_id] = (workshop, rule_value(ticket, rule))
    return result


def _maximum_matching_size(edges: list[tuple[Any, Any, str]]) -> int:
    adjacency: dict[Any, list[Any]] = {}
    for left, right, _ticket_id in edges:
        adjacency.setdefault(left, []).append(right)
    # 稳定顺序，便于不同 Python 进程得到同一最优规模。
    for values in adjacency.values():
        values.sort(key=lambda value: str(value))

    match_right: dict[Any, Any] = {}

    def augment(left: Any, seen: set[Any]) -> bool:
        for right in adjacency.get(left, ()):  # type: ignore[union-attr]
            if right in seen:
                continue
            seen.add(right)
            previous_left = match_right.get(right)
            if previous_left is None or augment(previous_left, seen):
                match_right[right] = left
                return True
        return False

    size = 0
    for left in sorted(adjacency, key=lambda value: str(value)):
        if augment(left, set()):
            size += 1
    return size


def minimum_change_ids(
    tickets: Iterable[Any],
    primary_rule: Any = None,
    standby_rule: Any = None,
    groups: dict[str, dict[str, tuple[str, Any]]] | None = None,
) -> list[str]:
    """求最少需要改号的工票 ID。

    两套等价类构成二分图：左节点是主库等价类，右节点是备用库等价类，每张票
    是连接两个节点的边。保留票不能共享任一等价类，因此保留集合恰为匹配。
    在所有最大匹配中，按 ``(serial, id)`` 尽量保留登记更早、ID 更小的票。
    """
    ticket_list = list(tickets)
    if groups is None:
        groups = group_maps(ticket_list, primary_rule, standby_rule)

    left_ids: dict[tuple[str, Any], str] = {}
    right_ids: dict[tuple[str, Any], str] = {}
    endpoints: dict[str, tuple[str, str]] = {}
    edges: list[tuple[str, str, str]] = []
    for ticket in ticket_list:
        ticket_id = str(ticket_field(ticket, "id"))
        left_key = groups[PRIMARY][ticket_id]
        right_key = groups[STANDBY][ticket_id]
        left = left_ids.setdefault(left_key, f"P{len(left_ids)}")
        right = right_ids.setdefault(right_key, f"S{len(right_ids)}")
        endpoints[ticket_id] = (left, right)
        edges.append((left, right, ticket_id))

    target_size = _maximum_matching_size(edges)
    blocked_left: set[str] = set()
    blocked_right: set[str] = set()
    kept: list[str] = []

    ordered = sorted(ticket_list, key=priority_key)
    for ticket in ordered:
        ticket_id = str(ticket_field(ticket, "id"))
        left, right = endpoints[ticket_id]
        if left in blocked_left or right in blocked_right:
            continue

        blocked_left.add(left)
        blocked_right.add(right)
        residual = [
            edge for edge in edges
            if edge[0] not in blocked_left and edge[1] not in blocked_right
        ]
        possible = len(kept) + 1 + _maximum_matching_size(residual)
        if possible >= target_size:
            kept.append(ticket_id)
        else:
            blocked_left.remove(left)
            blocked_right.remove(right)

    if len(kept) != target_size:  # pragma: no cover - 算法兜底断言
        raise DualOrderError("双库最少改号匹配求解失败")
    kept_set = set(kept)
    return [str(ticket_field(t, "id")) for t in ordered if str(ticket_field(t, "id")) not in kept_set]


def candidate_codes(ticket_id: str) -> Iterable[str]:
    """固定候选序列：R-ID，随后 R-ID-2、R-ID-3……（没有 -1）。"""
    stem = f"R-{ticket_id}"
    yield stem
    suffix = 2
    while True:
        yield f"{stem}-{suffix}"
        suffix += 1


def _allocate_aliases(
    tickets: list[Any],
    changed_ids: list[str],
    groups: dict[str, dict[str, tuple[str, Any]]],
    primary_rule: Any = None,
    standby_rule: Any = None,
    supplied: dict[str, str] | None = None,
) -> dict[str, str]:
    by_id = {str(ticket_field(t, "id")): t for t in tickets}
    supplied = supplied or {}
    aliases: dict[str, str] = {}

    # 改号票的原等价键会随旧号一起释放；最终占用只来自保留票和已分配别名。
    changed_set = set(changed_ids)
    occupied = {
        side: {groups[side][tid] for tid in groups[side] if tid not in changed_set}
        for side in SIDES
    }

    for ticket_id in changed_ids:
        ticket = by_id[ticket_id]
        if ticket_id in supplied:
            # 显式别名通常来自真实双库试写；纯函数不臆测其可用性，留待实际验号。
            aliases[ticket_id] = supplied[ticket_id]
            continue

        chosen: str | None = None
        # 每个边至多占用一个等价类；票数规模内必有候选，加系数防御模糊规则塌缩。
        limit = max(len(tickets) + 2, 16) * 10
        for index, proposed in enumerate(candidate_codes(ticket_id)):
            if index >= limit:
                raise DualOrderError(f"工票 {ticket_id} 未分配到双库均可用别名")
            trial_ticket = _with_code(ticket, proposed)
            keys = {
                PRIMARY: (
                    str(ticket_field(ticket, "workshop")),
                    rule_value(trial_ticket, primary_rule),
                ),
                STANDBY: (
                    str(ticket_field(ticket, "workshop")),
                    rule_value(trial_ticket, standby_rule),
                ),
            }
            if keys[PRIMARY] in occupied[PRIMARY] or keys[STANDBY] in occupied[STANDBY]:
                continue
            occupied[PRIMARY].add(keys[PRIMARY])
            occupied[STANDBY].add(keys[STANDBY])
            chosen = proposed
            break
        if chosen is None:  # pragma: no cover
            raise DualOrderError(f"工票 {ticket_id} 未分配到双库均可用别名")
        aliases[ticket_id] = chosen
    return aliases


def _with_code(ticket: Any, code: str) -> Any:
    data = serialize_ticket(ticket)
    data["code"] = code
    return data


def _now() -> int:
    return int(time.time())


def initial_side_state(side: str, rule_version: str | None) -> dict[str, Any]:
    return {
        "side": side,
        "label": SIDE_LABELS[side],
        "status": PENDING,
        "rule_version": str(rule_version if rule_version is not None else "unversioned"),
        "version": str(rule_version if rule_version is not None else "unversioned"),
        "order_hash": None,
        "checked_ids": [],
        "verified_ids": [],
        "verified": False,
        "digest": None,
        "attempts": 0,
        "error": None,
        "previous_rule_version": None,
        "verified_at": None,
        "updated_at": None,
    }


class SharedOrder:
    """一张双库共用改号单及其可恢复验号状态。"""

    def __init__(self, data: dict[str, Any]):
        self.data = data

    @classmethod
    def plan(
        cls,
        tickets: Iterable[Any] | dict[str, Any],
        budget: int = 6,
        *,
        primary_rule: Any = None,
        standby_rule: Any = None,
        primary_version: str | None = None,
        standby_version: str | None = None,
        rule_versions: dict[str, Any] | None = None,
        aliases: dict[str, str] | None = None,
        order_id: str | None = None,
        case_id: int | str | None = None,
        created_at: int | None = None,
        allocate: bool = True,
    ) -> "SharedOrder":
        if isinstance(tickets, dict):
            # 方便直接传 scenario payload。
            raw_tickets = tickets.get("tickets")
            if not isinstance(raw_tickets, list):
                raise DualOrderError("payload 必须包含 tickets 列表")
            ticket_list = list(raw_tickets)
        else:
            ticket_list = list(tickets)
        if not 0 <= int(budget) <= 1_000_000:
            raise DualOrderError("改号额度必须是 0 到 1,000,000 的整数")
        budget = int(budget)

        versions = {
            PRIMARY: str((rule_versions or {}).get(PRIMARY, primary_version) or "unversioned"),
            STANDBY: str((rule_versions or {}).get(STANDBY, standby_version) or "unversioned"),
        }
        maps = group_maps(ticket_list, primary_rule, standby_rule)
        changed_ids = minimum_change_ids(ticket_list, groups=maps)
        changed_set = set(changed_ids)
        required = len(changed_ids)
        ordered = sorted(ticket_list, key=priority_key)

        alias_map: dict[str, str] = {}
        if required <= budget and allocate:
            alias_map = _allocate_aliases(
                ordered, changed_ids, maps, primary_rule, standby_rule, aliases
            )
        elif aliases:
            alias_map = dict(aliases)

        items: list[dict[str, Any]] = []
        for ticket in ordered:
            tid = str(ticket_field(ticket, "id"))
            original = str(ticket_field(ticket, "code"))
            changed = tid in changed_set
            if not changed:
                target = original
                action = KEPT_ACTION
            elif required > budget:
                target = alias_map.get(tid)
                action = PENDING_BUDGET_ACTION
            else:
                target = alias_map.get(tid)
                action = PENDING_TRIAL_ACTION
            items.append({
                "ticket_id": tid,
                "id": tid,
                "workshop": str(ticket_field(ticket, "workshop")),
                "serial": int(ticket_field(ticket, "serial")),
                "original_code": original,
                "code": original,
                "target_code": target,
                "proposed_code": target,
                "changed": changed,
                "action": action,
            })

        order_key = digest({
            "tickets": [serialize_ticket(t) for t in ordered],
            "budget": budget,
        })
        data: dict[str, Any] = {
            "schema": "shared-change-order/v1",
            "order_id": order_id or f"SCO-{order_key[:12].upper()}",
            "case_id": case_id,
            "order_key": order_key,
            "order_hash": "",
            "budget": budget,
            "required_count": required,
            "change_count": required,
            "minimum_change_count": required,
            "actionable_change_count": min(required, budget),
            "over_quota_count": max(0, required - budget),
            "minimum_changes": True,
            "status": BUDGET_HOLD if required > budget else PLANNED,
            "created_at": created_at if created_at is not None else _now(),
            "updated_at": _now(),
            "tickets": [serialize_ticket(t) for t in ordered],
            "kept_ids": [str(ticket_field(t, "id")) for t in ordered if str(ticket_field(t, "id")) not in changed_set],
            "changed_ids": changed_ids,
            "items": items,
            "rule_versions": versions,
            "sides": {side: initial_side_state(side, versions[side]) for side in SIDES},
            "handoff": None,
        }
        order = cls(data)
        order.data["order_hash"] = digest(order._hash_body())
        for side in SIDES:
            order.data["sides"][side]["order_hash"] = order.data["order_hash"]
        order._refresh_status()
        return order

    @classmethod
    def restore(cls, snapshot: dict[str, Any] | str | bytes) -> "SharedOrder":
        if isinstance(snapshot, (str, bytes)):
            snapshot = json.loads(snapshot)
        if not isinstance(snapshot, dict) or "items" not in snapshot or "sides" not in snapshot:
            raise DualOrderError("不是有效的双库改号单快照")
        order = cls(copy.deepcopy(snapshot))
        order._refresh_status()
        return order

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.data)

    def to_json(self) -> str:
        return json.dumps(self.snapshot(), ensure_ascii=False, sort_keys=True)

    def _hash_body(self) -> dict[str, Any]:
        return {
            "order_key": self.data.get("order_key"),
            "budget": self.data.get("budget"),
            "items": [
                {
                    "ticket_id": item["ticket_id"],
                    "workshop": item["workshop"],
                    "original_code": item["original_code"],
                    "target_code": item.get("target_code"),
                    "changed": item["changed"],
                }
                for item in self.data["items"]
            ],
        }

    def recompute_hash(self) -> str:
        self.data["order_hash"] = digest(self._hash_body())
        # 改单后所有旧边结论都不再针对同一张单。
        for side in SIDES:
            state = self.data["sides"][side]
            if state.get("status") == VERIFIED:
                state.update({
                    "status": STALE,
                    "order_hash": self.data["order_hash"],
                    "checked_ids": [],
                    "verified_ids": [],
                    "digest": None,
                    "error": "改号单内容已变化，旧试写结果作废",
                    "verified_at": None,
                })
            else:
                state["order_hash"] = self.data["order_hash"]
        self._refresh_status()
        return self.data["order_hash"]

    def set_alias(self, ticket_id: str, target_code: str) -> None:
        for item in self.data["items"]:
            if item["ticket_id"] == ticket_id:
                item["target_code"] = target_code
                item["proposed_code"] = target_code
                if self.data["required_count"] <= self.data["budget"]:
                    item["action"] = PENDING_TRIAL_ACTION
                self.recompute_hash()
                return
        raise DualOrderError(f"改号单没有工票 {ticket_id}")

    def side_state(self, side: Any) -> dict[str, Any]:
        side_name = normalize_side(side)
        return self.data["sides"][side_name]

    # 更贴近英文测试/调用习惯的别名。
    side = side_state

    def current_rule_version(self, side: Any) -> str:
        return self.data["rule_versions"][normalize_side(side)]

    def update_rule(self, side: Any, rule_version: Any = "v2") -> dict[str, Any]:
        """更新某一边判重规则版本，并只作废该边旧试写结果。"""
        side_name = normalize_side(side)
        new_version = str(rule_version)
        current = self.data["rule_versions"].get(side_name)
        state = self.data["sides"][side_name]
        if current == new_version and state.get("rule_version") == new_version:
            return self.snapshot()
        self.data["rule_versions"][side_name] = new_version
        state["previous_rule_version"] = state.get("rule_version")
        state["rule_version"] = new_version
        state["version"] = new_version
        state["status"] = STALE if state.get("checked_ids") or state.get("verified_ids") else PENDING
        state["checked_ids"] = []
        state["verified_ids"] = []
        state["verified"] = False
        state["digest"] = None
        state["order_hash"] = self.data["order_hash"]
        state["verified_at"] = None
        state["error"] = f"{SIDE_LABELS[side_name]}判重规则已更新，旧试写结果作废"
        state["updated_at"] = _now()
        self.data["updated_at"] = _now()
        self._refresh_status()
        return self.snapshot()

    #: 常见近义方法名。
    rule_updated = update_rule
    invalidate_rule = update_rule

    def invalidate_side(self, side: Any, reason: str = "试写结果已作废") -> None:
        side_name = normalize_side(side)
        state = self.side_state(side_name)
        state.update({
            "status": STALE,
            "checked_ids": [],
            "verified_ids": [],
            "verified": False,
            "digest": None,
            "verified_at": None,
            "error": reason,
            "updated_at": _now(),
        })
        self._refresh_status()

    def begin(self, side: Any, rule_version: Any = None) -> dict[str, Any]:
        side_name = normalize_side(side)
        if rule_version is not None and str(rule_version) != self.current_rule_version(side_name):
            self.update_rule(side_name, rule_version)
        state = self.side_state(side_name)
        if state["status"] in (VERIFIED,) and self.is_side_valid(side_name):
            return state
        state["status"] = VERIFYING
        state["error"] = None
        state["attempts"] = int(state.get("attempts") or 0) + 1
        state["updated_at"] = _now()
        self._refresh_status()
        return state

    def _pending_items(self) -> list[dict[str, Any]]:
        if self.data["status"] == BUDGET_HOLD or self.data["required_count"] > self.data["budget"]:
            raise BudgetExceeded(
                f"最少需改号 {self.data['required_count']} 张，额度 {self.data['budget']} 张；超出部分留待处理"
            )
        items = []
        for item in self.data["items"]:
            if not item.get("target_code"):
                raise DualOrderError(f"工票 {item['ticket_id']} 缺少双库共用目标票号")
            items.append(item)
        return items

    def verify_side(
        self,
        side: Any,
        verifier: Callable[[dict[str, Any], dict[str, Any], str], bool | None] | None = None,
        *,
        rule_version: Any = None,
        fail_after: int | None = None,
        interrupt_after: int | None = None,
        save: Callable[["SharedOrder"], None] | None = None,
        should_interrupt: Callable[[int, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        """验某一边；已在 ``checked_ids`` 中的票跳过，因此可恢复续验。

        ``verifier(item, side_state, side_name)`` 返回 False 表示实际库唯一键拒绝；
        抛出 :class:`TrialInterrupted`/:class:`InterruptedError` 表示试写中断。
        每次推进后都会调用 ``save(self)``，便于把快照提交到数据库。
        """
        side_name = normalize_side(side)
        self.begin(side_name, rule_version)
        state = self.side_state(side_name)
        items = self._pending_items()
        if interrupt_after is not None and fail_after is None:
            fail_after = interrupt_after
        checked = set(state["checked_ids"])
        processed = 0

        def persist() -> None:
            self.data["updated_at"] = _now()
            self._refresh_status()
            if save is not None:
                save(self)

        if fail_after == 0:
            state["status"] = INTERRUPTED
            state["error"] = "试写在开始前中断，可从断点继续"
            state["updated_at"] = _now()
            persist()
            raise TrialInterrupted(state["error"])

        persist()
        for item in items:
            tid = item["ticket_id"]
            if tid in checked:
                continue
            try:
                accepted = True if verifier is None else verifier(item, state, side_name)
            except (TrialInterrupted, InterruptedError) as exc:
                state["status"] = INTERRUPTED
                state["error"] = str(exc) or "试写中断"
                state["updated_at"] = _now()
                persist()
                raise TrialInterrupted(state["error"]) from exc
            except Exception as exc:
                # 未知异常也按中断保留进度并继续向上抛；若是明确重号则置 failed。
                if isinstance(exc, VerificationFailed):
                    state["status"] = FAILED
                    state["error"] = str(exc)
                    persist()
                    raise
                state["status"] = INTERRUPTED
                state["error"] = str(exc) or "试写中断"
                persist()
                raise

            if accepted is False:
                state["status"] = FAILED
                state["error"] = f"{SIDE_LABELS[side_name]}实际规则拒绝 {tid} -> {item.get('target_code')}"
                persist()
                raise VerificationFailed(state["error"])

            checked.add(tid)
            state["checked_ids"] = sorted(checked)
            state["verified_ids"] = list(state["checked_ids"])
            processed += 1
            persist()

            if fail_after is not None and processed >= int(fail_after):
                state["status"] = INTERRUPTED
                state["error"] = f"已验 {processed} 张后中断，可从断点继续"
                persist()
                raise TrialInterrupted(state["error"])
            if should_interrupt is not None and should_interrupt(processed, item):
                state["status"] = INTERRUPTED
                state["error"] = "试写中断，可从断点继续"
                persist()
                raise TrialInterrupted(state["error"])

        state["status"] = VERIFIED
        state["verified_ids"] = list(state["checked_ids"])
        state["order_hash"] = self.data["order_hash"]
        state["rule_version"] = self.current_rule_version(side_name)
        state["version"] = state["rule_version"]
        state["digest"] = digest({
            "order_hash": self.data["order_hash"],
            "checked_ids": state["checked_ids"],
            "rule_version": state["rule_version"],
        })
        state["error"] = None
        state["verified_at"] = _now()
        state["updated_at"] = _now()
        for item in self.data["items"]:
            if item["changed"]:
                item["action"] = DUAL_VERIFIED_ACTION if self.both_verified() else "一边已验"
        persist()
        return self.snapshot()

    #: 恢复入口与首次验号共用同一套幂等逻辑。
    resume = verify_side
    continue_verification = verify_side

    def is_side_valid(self, side: Any = None) -> bool:
        if side is not None:
            side_name = normalize_side(side)
            state = self.side_state(side_name)
            return (
                state.get("status") == VERIFIED
                and state.get("order_hash") == self.data.get("order_hash")
                and state.get("rule_version") == self.current_rule_version(side_name)
            )
        return all(self.is_side_valid(name) for name in SIDES)

    def side_verified(self, side: Any) -> bool:
        return self.is_side_valid(side)

    def both_verified(self) -> bool:
        return self.data.get("required_count", 0) <= self.data.get("budget", 0) and self.is_side_valid()

    def can_handoff(self) -> bool:
        return self.both_verified()

    #: 常见近义命名。
    handoff_ready = can_handoff
    ready_for_review = can_handoff

    def blockers(self) -> list[str]:
        if self.data["required_count"] > self.data["budget"]:
            return [f"最少需改号 {self.data['required_count']} 张，额度仅 {self.data['budget']} 张，余单留待处理"]
        blockers: list[str] = []
        for side in SIDES:
            state = self.side_state(side)
            if not self.is_side_valid(side):
                reason = state.get("error") or f"{SIDE_LABELS[side]}尚未验讫（{state.get('status')}）"
                blockers.append(reason)
        if self.data.get("order_hash") and any(
            state.get("order_hash") != self.data["order_hash"] for state in self.data["sides"].values()
        ):
            blockers.append("两边应验同一张改号单")
        return blockers

    def handoff_document(self, *, actor: str | None = None) -> dict[str, Any]:
        if not self.can_handoff():
            raise HandoffBlocked("；".join(self.blockers()) or "两边尚未验过同一张改号单")
        rows = []
        for item in self.data["items"]:
            rows.append({
                "工票 ID": item["ticket_id"],
                "工作间": item["workshop"],
                "原票号": item["original_code"],
                "目标票号": item["target_code"],
                "动作": DUAL_VERIFIED_ACTION if item["changed"] else KEPT_ACTION,
            })
        document = {
            "schema": "shared-change-handoff/v1",
            "order_id": self.data["order_id"],
            "order_hash": self.data["order_hash"],
            "case_id": self.data.get("case_id"),
            "actor": actor,
            "issued_at": _now(),
            "rule_versions": dict(self.data["rule_versions"]),
            "sides": {
                side: {
                    "status": VERIFIED,
                    "label": SIDE_LABELS[side],
                    "rule_version": self.data["sides"][side]["rule_version"],
                    "digest": self.data["sides"][side]["digest"],
                    "verified_at": self.data["sides"][side].get("verified_at"),
                }
                for side in SIDES
            },
            "metrics": {
                "票数": len(self.data["items"]),
                "最少改号": self.data["required_count"],
                "改号额度": self.data["budget"],
                "主库已验": 1,
                "备用库已验": 1,
            },
            "rows": rows,
        }
        document["digest"] = digest({key: value for key, value in document.items() if key != "digest"})
        self.data["handoff"] = {
            "order_hash": document["order_hash"],
            "digest": document["digest"],
            "issued_at": document["issued_at"],
            "actor": actor,
        }
        self.data["handoff_document"] = copy.deepcopy(document)
        self._refresh_status()
        return document

    #: 近义方法名。
    handoff = handoff_document

    def try_handoff(self, **kwargs: Any) -> tuple[bool, dict[str, Any] | list[str]]:
        """不抛异常的交接闸入口；成功返回 ``(True, document)``。"""
        if not self.can_handoff():
            return False, self.blockers()
        return True, self.handoff_document(**kwargs)

    def _refresh_status(self) -> str:
        for side in SIDES:
            valid = self.is_side_valid(side)
            self.data["sides"][side]["verified"] = valid
            self.data["sides"][side]["valid"] = valid
            self.data["sides"][side]["stale"] = self.data["sides"][side].get("status") == STALE
            self.data["sides"][side]["interrupted"] = self.data["sides"][side].get("status") == INTERRUPTED
            self.data["sides"][side]["failed"] = self.data["sides"][side].get("status") == FAILED
        self.data["handoff_ready"] = self.can_handoff()
        self.data["both_verified"] = self.is_side_valid()
        if self.data["required_count"] > self.data["budget"]:
            status = BUDGET_HOLD
        elif self.is_side_valid():
            status = VERIFIED
        else:
            statuses = [self.side_state(side).get("status") for side in SIDES]
            valid_count = sum(self.is_side_valid(side) for side in SIDES)
            if valid_count == 1:
                status = PARTIALLY_VERIFIED
            elif INTERRUPTED in statuses:
                status = INTERRUPTED
            elif FAILED in statuses:
                status = FAILED
            elif STALE in statuses:
                status = STALE
            elif VERIFYING in statuses:
                status = VERIFYING
            else:
                status = PLANNED
        self.data["status"] = status
        return status


class InMemoryOrderStore:
    """测试或单进程演示用的持久化字典；生产可把 :meth:`snapshot` 存入 JSON 列。"""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}

    def save(self, order: SharedOrder) -> dict[str, Any]:
        snapshot = order.snapshot()
        self.orders[snapshot["order_id"]] = snapshot
        return snapshot

    def get(self, order_id: str) -> SharedOrder:
        if order_id not in self.orders:
            raise KeyError(order_id)
        return SharedOrder.restore(self.orders[order_id])


class DualVerificationService:
    """把创建、断点续验、规则失效和交接闸收口到一个门面。"""

    def __init__(
        self,
        store: InMemoryOrderStore | Any | None = None,
        *,
        primary_rule: Any = None,
        standby_rule: Any = None,
        primary_version: str = "primary-rule-v1",
        standby_version: str = "standby-rule-v1",
    ) -> None:
        self.store = store or InMemoryOrderStore()
        self.primary_rule = primary_rule
        self.standby_rule = standby_rule
        self.primary_version = primary_version
        self.standby_version = standby_version

    def create(self, tickets: Any, budget: int = 6, **kwargs: Any) -> SharedOrder:
        options = {
            "primary_rule": self.primary_rule,
            "standby_rule": self.standby_rule,
            "primary_version": self.primary_version,
            "standby_version": self.standby_version,
        }
        options.update(kwargs)
        order = SharedOrder.plan(tickets, budget, **options)
        self.store.save(order)
        return order

    def _loaded(self, order_id: str) -> SharedOrder:
        if hasattr(self.store, "get_order"):
            return self.store.get_order(order_id)
        return self.store.get(order_id)

    def _save(self, order: SharedOrder) -> None:
        if hasattr(self.store, "save_order"):
            self.store.save_order(order)
        else:
            self.store.save(order)

    def verify(self, order_id: str, side: Any, verifier: Callable[..., Any] | None = None, **kwargs: Any) -> SharedOrder:
        order = self._loaded(order_id)
        kwargs.setdefault("save", self._save)
        order.verify_side(side, verifier, **kwargs)
        return order

    def resume(self, order_id: str, side: Any, verifier: Callable[..., Any] | None = None, **kwargs: Any) -> SharedOrder:
        return self.verify(order_id, side, verifier, **kwargs)

    def update_rule(self, order_id: str, side: Any, version: Any) -> SharedOrder:
        order = self._loaded(order_id)
        order.update_rule(side, version)
        self._save(order)
        return order

    def handoff(self, order_id: str, **kwargs: Any) -> dict[str, Any]:
        order = self._loaded(order_id)
        document = order.handoff_document(**kwargs)
        self._save(order)
        return document


# 便于 ``from ...dual import plan_dual_write, verify_dual`` 一类调用。
def plan_dual_write(tickets: Any, budget: int = 6, **kwargs: Any) -> SharedOrder:
    return SharedOrder.plan(tickets, budget, **kwargs)


def verify_dual(order: SharedOrder | dict | str, verifiers: dict[str, Callable[..., Any]] | None = None, **kwargs: Any) -> SharedOrder:
    order = order if isinstance(order, SharedOrder) else SharedOrder.restore(order)
    verifiers = verifiers or {}
    for side in SIDES:
        order.verify_side(side, verifiers.get(side), **kwargs)
    return order


# 近义类型/函数名，方便不同测试与调用习惯。
SharedChangeOrder = SharedOrder
DualOrder = SharedOrder
DualVerification = SharedOrder
DualWriteCoordinator = DualVerificationService
plan_dual = plan_dual_write
plan_shared_order = SharedOrder.plan
verify_both_sides = verify_dual
