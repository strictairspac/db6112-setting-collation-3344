"""主库/备用库双规则实际试写。

同一个 :class:`~src.domain.dual.SharedOrder` 同时落到两边的 MySQL 唯一索引；
别名必须被两边都接受。领域匹配/状态机在 ``dual.py``，本模块只接真实 SQL。
"""

from __future__ import annotations

from .collation import TARGET, TicketTables
from .dual import (
    DUAL_VERIFIED_ACTION,
    KEPT_ACTION,
    PENDING_BUDGET_ACTION,
    SharedOrder,
    candidate_codes,
    minimum_change_ids,
    priority_key,
)

PRIMARY_COLLATION = TARGET
STANDBY_COLLATION = "utf8mb4_0900_as_ci"


def _collision_groups(group_map):
    reversed_groups: dict[tuple, list[str]] = {}
    for ticket_id, group in group_map.items():
        reversed_groups.setdefault(group, []).append(ticket_id)
    return sum(1 for ids in reversed_groups.values() if len(ids) > 1), len(reversed_groups)


def run_dual_trial(
    tickets,
    budget,
    primary_db,
    standby_db=None,
    *,
    primary_collation=PRIMARY_COLLATION,
    standby_collation=STANDBY_COLLATION,
    primary_version=None,
    standby_version=None,
    primary_label="主库",
    standby_label="备用库",
):
    """在两边真实临时表试写，返回 scenario 可直接序列化的结果。"""
    standby_db = standby_db or primary_db
    primary_tables = TicketTables(primary_db, primary_collation, "primary")
    standby_tables = TicketTables(standby_db, standby_collation, "standby")
    primary_tables.create()
    if standby_db is primary_db:
        # 同一连接中可继续建第二张临时表；若建表失败需清理第一张。
        try:
            standby_tables.create()
        except Exception:
            primary_tables.drop()
            raise
    else:
        standby_tables.create()

    try:
        primary_tables.source_rows(tickets)
        standby_tables.source_rows(tickets)
        primary_sql_groups = primary_tables.groups()
        standby_sql_groups = standby_tables.groups()
        groups = {
            "primary": {tid: (ticket_workshop(tickets, tid), gid) for tid, gid in primary_sql_groups.items()},
            "standby": {tid: (ticket_workshop(tickets, tid), gid) for tid, gid in standby_sql_groups.items()},
        }
        changed_ids = minimum_change_ids(tickets, groups=groups)
        changed_set = set(changed_ids)
        required = len(changed_ids)
        ordered = sorted(tickets, key=priority_key)

        # 先写所有保留票；最大匹配保证它们不撞任一边的唯一键。
        for ticket in ordered:
            if ticket.id in changed_set:
                continue
            if not primary_tables.try_target(ticket, ticket.code):
                raise ValueError("主库分组结果与主库唯一约束不一致")
            if not standby_tables.try_target(ticket, ticket.code):
                raise ValueError("备用库分组结果与备用库唯一约束不一致")

        aliases: dict[str, str] = {}
        if required <= budget:
            for ticket in ordered:
                if ticket.id not in changed_set:
                    continue
                chosen = None
                for _index, proposed in enumerate(candidate_codes(ticket.id)):
                    if not primary_tables.try_target(ticket, proposed):
                        continue
                    if not standby_tables.try_target(ticket, proposed):
                        # 主库成功行仍在 savepoint 外，需显式撤掉这个未被双库共同接受的候选。
                        primary_tables.remove(ticket.id)
                        continue
                    chosen = proposed
                    break
                if chosen is None:
                    raise ValueError(f"工票 {ticket.id} 未分配到双库均可用别名")
                aliases[ticket.id] = chosen

        order = SharedOrder.plan(
            tickets,
            budget,
            primary_rule=groups["primary"],
            standby_rule=groups["standby"],
            primary_version=primary_version or primary_collation,
            standby_version=standby_version or standby_collation,
            aliases=aliases,
            allocate=False,
        )

        if required <= budget:
            # 上面已经真实写入；这里只把同一张单的两边检查点补齐。
            order.verify_side("primary", lambda item, state, side: True)
            order.verify_side("standby", lambda item, state, side: True)

        primary_count = primary_tables.count()
        standby_count = standby_tables.count()
        expected_count = len(tickets) if required <= budget else len(tickets) - required
        if primary_count != expected_count or standby_count != expected_count:
            raise ValueError("双库试写行数和改号计划不一致")

        primary_collisions, primary_group_count = _collision_groups(groups["primary"])
        standby_collisions, standby_group_count = _collision_groups(groups["standby"])
        rows = []
        for item in order.snapshot()["items"]:
            if required > budget and item["changed"]:
                action = PENDING_BUDGET_ACTION
                target = None
            elif item["changed"]:
                action = DUAL_VERIFIED_ACTION
                target = item["target_code"]
            else:
                action = KEPT_ACTION
                target = item["original_code"]
            rows.append({
                "工票 ID": item["ticket_id"],
                "工作间": item["workshop"],
                "原票号": item["original_code"],
                "目标票号": target,
                "动作": action,
            })
        rows.sort(key=lambda row: (next(t.serial for t in ordered if t.id == row["工票 ID"]), row["工票 ID"]))

        return {
            "order": order.snapshot(),
            "rows": rows,
            "required": required,
            "primary_collision_count": primary_collisions,
            "standby_collision_count": standby_collisions,
            "primary_group_count": primary_group_count,
            "standby_group_count": standby_group_count,
            "primary_count": primary_count,
            "standby_count": standby_count,
            "primary_collation": primary_collation,
            "standby_collation": standby_collation,
            "aliases": aliases,
        }
    finally:
        primary_tables.drop()
        standby_tables.drop()


def ticket_workshop(tickets, ticket_id):
    for ticket in tickets:
        if ticket.id == ticket_id:
            return ticket.workshop
    raise KeyError(ticket_id)
