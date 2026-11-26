export const States = Object.freeze({
  queued: "等待执行", done: "已完成", failed: "执行失败",
  planned: "待试写", verifying: "试写中", verified: "两边已验",
  interrupted: "已中断", stale: "规则已更新·旧结果作废",
  budget_hold: "超额度·留待处理", partially_verified: "一边已验",
  pending: "待验号",
});

export const Actions = Object.freeze({
  create_case: "登记资料", enqueue: "提交执行", done: "执行完成", failed: "执行失败", review: "复核签署",
  create_dual_order: "建立双库改号单", verify_dual_side: "单边试写", update_dual_rule: "更新判重规则", dual_handoff: "双库交接",
});
