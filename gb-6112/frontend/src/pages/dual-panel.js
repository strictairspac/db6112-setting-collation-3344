import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { status } from "../components/common/status.js";
import { submit } from "../hooks/submit.js";
import { el } from "../utils/dom.js";
import { download } from "../utils/format.js";

const SIDES = [
  ["primary", "主库"],
  ["standby", "备用库"],
];

function sideCard(order, side, label, reload) {
  const state = order?.sides?.[side];
  const valid = state?.status === "verified" && state.order_hash === order?.order_hash;
  const version = el("input", {
    name: `${side}_version`,
    value: state?.rule_version || `${side}-rule-v2`,
    "aria-label": `${label}规则版本`,
  });
  const message = el("p", { class: "dual-side-message", role: "status" },
    state?.error || (valid ? "旧试写结果有效" : `当前状态：${state?.status || "pending"}`));

  async function act(action, body, button) {
    button.disabled = true;
    message.textContent = "处理中…";
    try {
      await action(body);
      await reload();
    } catch (error) {
      message.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  return el("article", { class: `dual-side ${valid ? "is-verified" : ""}`, "data-side": side },
    el("header", {}, el("strong", {}, label), status(valid ? "verified" : (state?.status || "pending"))),
    el("p", { class: "dual-progress" },
      `已验 ${state?.checked_ids?.length || 0}/${order?.items?.length || 0} 张 · 规则 ${state?.rule_version || "—"}`),
    message,
    el("div", { class: "button-row" },
      el("button", {
        type: "button",
        onclick: event => act(payload => api.verifyDualSide(order.order_id, payload), {
          side, rule_version: state?.rule_version,
        }, event.currentTarget),
      }, "继续试写验号"),
      el("button", {
        type: "button",
        class: "quiet",
        onclick: event => act(payload => api.verifyDualSide(order.order_id, payload), {
          side, rule_version: state?.rule_version, fail_after: 1,
        }, event.currentTarget),
      }, "验一张后中断")),
    el("div", { class: "rule-update" },
      version,
      el("button", {
        type: "button",
        class: "quiet",
        onclick: event => act(payload => api.updateDualRule(order.order_id, payload), {
          side, rule_version: version.value,
        }, event.currentTarget),
      }, "更新规则并作废本边")));
}

export function dualPanel(selected, user) {
  const feedback = errorText();
  const body = el("div", { class: "dual-panel-body" }, "可建立一张主库/备用库共用改号单，并演练单边中断、续验和规则更新失效。");
  let order = null;

  async function reload() {
    if (!order?.order_id) return;
    const row = await api.dualOrder(order.order_id);
    order = row.snapshot;
    render();
  }

  function render() {
    body.replaceChildren();
    if (!order) {
      const parameter = el("input", { name: "parameter", type: "number", min: 0, max: 250, value: 6, required: true });
      const form = el("form", { class: "dual-create-form" },
        field("改号额度", parameter, "最少改号数超过额度时整单留待处理。"),
        el("button", { type: "submit" }, "建立双库共用改号单"),
        feedback);
      submit(form, async values => {
        feedback.textContent = "";
        try {
          const row = selected?.id
            ? await api.createCaseDualOrder(selected.id, { parameter: Number(values.get("parameter")) })
            : await api.createDualOrder({ payload: selected?.payload || { tickets: [] }, parameter: Number(values.get("parameter")) });
          order = row.snapshot;
          render();
        } catch (error) {
          feedback.textContent = error.message;
        }
      });
      body.append(form);
      return;
    }

    const ready = order.status === "verified";
    const id = order.order_id;
    const head = el("div", { class: "dual-order-head" },
      el("strong", { "data-testid": "dual-order-id" }, id),
      status(ready ? "verified" : order.status),
      el("p", {}, `最少改号 ${order.required_count} 张 / 额度 ${order.budget} 张 / 状态 ${order.status}`));
    const sides = el("div", { class: "dual-sides" }, SIDES.map(([side, label]) => sideCard(order, side, label, reload)));
    const actions = el("div", { class: "button-row" },
      el("button", { type: "button", onclick: reload }, "刷新状态"),
      el("button", {
        type: "button",
        ...(ready ? {} : { disabled: true }),
        onclick: async event => {
          event.currentTarget.disabled = true;
          feedback.textContent = "";
          try {
            await api.dualHandoff(id);
            await download(await api.exportDualHandoff(id), `dual-handoff-${id}.json`);
          } catch (error) {
            feedback.textContent = error.message;
          } finally {
            event.currentTarget.disabled = false;
          }
        },
      }, "两边已验 · 导出交接单"));
    body.append(head, sides, actions, feedback);
  }

  render();
  const operator = user?.role === "operator";
  return el("section", { class: "panel dual-panel", "data-testid": "dual-panel" },
    el("h2", {}, "双库试写与共用改号单"),
    operator ? body : el("p", {}, "当前角色可查看双库验号证据；写操作请使用资料操作员账号。"));
}
