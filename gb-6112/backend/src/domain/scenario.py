import os

from .collation import TARGET
from .dual_collation import STANDBY_COLLATION, run_dual_trial
from .fixtures import FIXTURES  # noqa: F401  re-exported for seed_demo
from .tickets import ticket_rows

__all__ = ["CONFIG", "FIXTURES", "run", "validate"]

CONFIG = {
    "title": "绒星镶坊·珠宝镶嵌工票转版",
    "team": "绒星镶坊 14 人制签与镶嵌组",
    "description": "同一冬展卷按主库与备用库的实际判重规则双库试写，共用一张最少改号单。",
    "direction": "双库规则差异、最少改号匹配、断点续验与交接闸",
    "mechanism": "MySQL 真实排序规则分组、双库目标唯一键试写、别名碰撞重试和规则版本失效。",
    "modules": ["转版审阅", "旧票卷宗", "目标试写", "改号交接"],
    "unit": "工票卷",
    "max_parameter": 250,
    "default_parameter": 6,
    "parameter_label": "本次允许改号张数",
    "facts": ["同间唯一", "双库实写", "断点续验", "规则版本"],
    "palette": 12,
    "fixture": "setting-tickets-north-1124.json",
}


def validate(payload):
    ticket_rows(payload)


def run(payload, parameter, db, standby_db=None):
    tickets = ticket_rows(payload)
    primary_collation = os.getenv("PRIMARY_COLLATION", TARGET)
    standby_collation = os.getenv("STANDBY_COLLATION", STANDBY_COLLATION)
    dual = run_dual_trial(
        tickets,
        parameter,
        db,
        standby_db,
        primary_collation=primary_collation,
        standby_collation=standby_collation,
        primary_version=os.getenv("PRIMARY_RULE_VERSION", primary_collation),
        standby_version=os.getenv("STANDBY_RULE_VERSION", standby_collation),
    )
    repair_count = dual["required"]
    collision_count = dual["primary_collision_count"]
    order = dual["order"]
    primary_verified = int(order["sides"]["primary"]["status"] == "verified")
    standby_verified = int(order["sides"]["standby"]["status"] == "verified")
    if repair_count <= parameter:
        summary = (
            f"{collision_count} 组同间冲突，改号 {repair_count} 张后全卷通过目标唯一约束。"
        )
        verification_summary = (
            f"同一张改号单已通过主库（{primary_collation}）和备用库"
            f"（{standby_collation}）试写，可交制签组。"
        )
    else:
        summary = f"需要改号 {repair_count} 张，预算 {parameter} 张；留待制签组处理。"
        verification_summary = "主库与备用库均不签发交接。"
    return {
        "summary": summary,
        "verification_summary": verification_summary,
        "metrics": {
            "冲突组": collision_count,
            "需改号": repair_count,
            "通过试写": dual["primary_count"],
            "最少改号": repair_count,
            "主库冲突组": dual["primary_collision_count"],
            "备用库冲突组": dual["standby_collision_count"],
            "主库已验": primary_verified,
            "备用库已验": standby_verified,
            "双库可交接": int(order["status"] == "verified"),
        },
        "rows": dual["rows"],
        "dual": order,
        "sides": order["sides"],
        "handoff_ready": order["status"] == "verified",
        "primary_collation": primary_collation,
        "standby_collation": standby_collation,
    }
