#!/usr/bin/env python3
"""NUMA 准入演练 · 端到端核对脚本（只用标准库）。

用法：
    python3 scripts/drill.py [--base-url http://127.0.0.1:8000] [--json scripts/drill-report.json]

脚本会对正在运行的演练台执行题面剧本：
  分支 release / reject：样例两区库存 → 扣住 O1(2核/2大页/VF, 先预留) 回执
                        → 办 O2(2核/2大页/无VF) 并先查其办结 → 放行/拒绝 O1
                        → 核对两单终态、各区余量、VF 领还台账；
  补充场景 C：总量够（4 核）但单区不够（每区 2 核）的 3 核申请；
  补充场景 D：after_receipt 策略对照（回执等待期不占核/大页，O2 抢先准入后 O1 放行失败回滚 VF）；
  手动重置两阶段：列清单 → 确认（样例/自定义配置），以及列出清单后与
        新申请、回执放行/拒绝交错时的过期保护与台账保留；
  接口负例：非法参数 400、重复处理回执 409、未知回执 404。
任何核对项失败则进程退出码为 1。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field


@dataclass
class Report:
    checks: list[dict] = field(default_factory=list)
    branches: dict = field(default_factory=dict)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" —— {detail}" if detail else ""))
        return bool(ok)

    @property
    def passed(self) -> bool:
        return all(c["ok"] for c in self.checks)


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _request(self, method: str, path: str, body=None, timeout: float = 10.0):
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"error": raw[:200]}
            return exc.code, payload

    def state(self) -> dict:
        status, payload = self._request("GET", "/api/state")
        if status != 200:
            raise RuntimeError(f"GET /api/state 失败：{status} {payload}")
        return payload

    def reset(self, zones=None) -> dict:
        status, payload = self._request("POST", "/api/reset", {"zones": zones} if zones else {})
        if status != 200 or not payload.get("ok"):
            raise RuntimeError(f"重置失败：{status} {payload}")
        return payload["state"]

    def submit(self, order: dict):
        status, payload = self._request("POST", "/api/orders", order)
        if status not in (200, 201) or not payload.get("ok"):
            raise RuntimeError(f"提交订单失败：{status} {payload}")
        return payload["order"]

    def resolve(self, rid: str, action: str):
        status, payload = self._request("POST", f"/api/receipts/{rid}/{action}", {})
        return status, payload

    def wait_terminal(self, oid: str, timeout: float = 10.0) -> dict:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            snap = self.state()
            order = next((o for o in snap["orders"] if o["id"] == oid), None)
            if order is not None:
                last = order
                if order["status"] in ("admitted", "receipt_rejected", "failed"):
                    return order
            time.sleep(0.2)
        raise RuntimeError(f"等待订单 {oid} 终态超时，最后状态：{last}")

    def prepare_reset(self, zones=None):
        status, payload = self._request(
            "POST", "/api/resets", {"zones": zones} if zones else {})
        if status != 200 or not payload.get("ok"):
            raise RuntimeError(f"列出重置清单失败：{status} {payload}")
        return payload["plan"], payload.get("state")

    def confirm_reset(self, plan_id: str):
        return self._request("POST", f"/api/resets/{plan_id}/confirm", {})


def free(snap: dict, zone_idx: int) -> dict:
    z = next(z for z in snap["zones"] if z["index"] == zone_idx)
    return {"cores": z["free"]["cores"], "hp": z["free"]["hugepages"], "vf": z["free"]["vf"]}


def vf_events(snap: dict, order_id: str) -> list[dict]:
    return [e for e in snap["vf_ledger"] if e["order_id"] == order_id]


O1 = {"cores": 2, "hugepages": 2, "vf": True,
      "policy": "reserve_first", "hold_receipt": True}
O2 = {"cores": 2, "hugepages": 2, "vf": False,
      "policy": "reserve_first", "hold_receipt": False}


def run_script_branch(cli: Client, report: Report, branch: str) -> dict:
    """题面主剧本：branch = 'release'（放行）或 'reject'（拒绝）。"""
    print(f"\n========== 题面剧本分支：{branch} ==========")
    result = {"branch": branch}
    snap = cli.reset()
    result["initial_free"] = {"z0": free(snap, 0), "z1": free(snap, 1)}
    report.check("初始余量 NUMA0={2核,2页,1VF}",
                 free(snap, 0) == {"cores": 2, "hp": 2, "vf": 1}, str(free(snap, 0)))
    report.check("初始余量 NUMA1={2核,0页,0VF}",
                 free(snap, 1) == {"cores": 2, "hp": 0, "vf": 0}, str(free(snap, 1)))

    print("-- 提交首单 O1：2核+2大页+VF，扣住回执，先预留 --")
    o1 = cli.submit(O1)
    result["o1_submit"] = o1
    print(f"   O1 -> status={o1['status']} zone=NUMA{o1['zone']} receipt={o1['receipt_id']}")
    report.check("O1 受理后为 waiting_receipt 且计划区 NUMA0",
                 o1["status"] == "waiting_receipt" and o1["zone"] == 0,
                 f"status={o1['status']}, zone={o1['zone']}")

    snap = cli.state()
    report.check("先预留：O1 占满 NUMA0（余量 0/0/0），资源不可重领",
                 free(snap, 0) == {"cores": 0, "hp": 0, "vf": 0}, str(free(snap, 0)))
    report.check("NUMA1 不受影响（2/0/0）",
                 free(snap, 1) == {"cores": 2, "hp": 0, "vf": 0}, str(free(snap, 1)))

    print("-- 提交第二单 O2：2核+2大页，无 VF（O1 回执仍扣住）--")
    o2_immediate = cli.submit(O2)
    o2 = cli.wait_terminal(o2_immediate["id"])
    result["o2_final"] = o2
    print(f"   O2 -> status={o2['status']} zone={o2['zone']}")
    print(f"   O2 原因：{o2['reason']}")
    report.check("第二单在等待回执期间被办结（非挂起）",
                 o2["status"] in ("admitted", "failed", "receipt_rejected"),
                 f"status={o2['status']}")
    report.check("O2 因单区容量约束失败（NUMA0 被预留占满 / NUMA1 无大页）",
                 o2["status"] == "failed" and o2["zone"] is None,
                 f"status={o2['status']}, zone={o2['zone']}")
    report.check("O2 失败前未领取资源（无半成品占用）",
                 o2["resources"] == [], f"resources={o2['resources']}")

    snap = cli.state()
    o1_still = next(o for o in snap["orders"] if o["id"] == o1["id"])
    report.check("O2 办结后 O1 仍处于等待回执，互不干扰",
                 o1_still["status"] == "waiting_receipt", o1_still["status"])

    print(f"-- 对 O1 回执 {o1['receipt_id']} 执行 {branch} --")
    status, payload = cli.resolve(o1["receipt_id"], branch)
    report.check(f"回执 {branch} 接口返回 200", status == 200 and payload.get("ok"),
                 f"http={status}")
    o1_final = payload["order"]
    snap = payload.get("state") or cli.state()
    result["o1_final"] = o1_final
    result["final_free"] = {"z0": free(snap, 0), "z1": free(snap, 1)}
    print(f"   O1 -> status={o1_final['status']}")
    print(f"   O1 说明：{o1_final['reason']}")

    f0, f1 = free(snap, 0), free(snap, 1)
    if branch == "release":
        report.check("放行后 O1 已准入且分配区 NUMA0",
                    o1_final["status"] == "admitted" and o1_final["zone"] == 0,
                    o1_final["status"])
        report.check("放行终态 NUMA0 余量全 0（2核/2页/1VF 均归 O1）",
                     f0 == {"cores": 0, "hp": 0, "vf": 0}, str(f0))
        report.check("放行终态 NUMA1 余量 {2核,0页,0VF}",
                     f1 == {"cores": 2, "hp": 0, "vf": 0}, str(f1))
        evs = vf_events(snap, o1["id"])
        has_claim = any(e["action"] == "claim" and e["resource_id"] == "numa0-vf0" for e in evs)
        has_return = any(e["action"] == "return" for e in evs)
        report.check("VF 台账：O1 领取 numa0-vf0 且无归还（持续持有）",
                     has_claim and not has_return,
                     "; ".join(f"{e['action']}:{e['resource_id']}" for e in evs))
        owned = [r["id"] for o in snap["orders"] if o["id"] == o1["id"] for r in o["resources"]]
        report.check("O1 名下资源恰为 z0 两核+两大页+一VF",
                     sorted(owned) == sorted(["numa0-core0", "numa0-core1",
                                              "numa0-hp0", "numa0-hp1", "numa0-vf0"]),
                     str(owned))
    else:
        report.check("拒绝后 O1 终态为 receipt_rejected",
                     o1_final["status"] == "receipt_rejected", o1_final["status"])
        report.check("拒绝后 O1 名下资源已清空（全部归还）",
                     o1_final["resources"] == [], str(o1_final["resources"]))
        report.check("拒绝终态余量恢复样例 NUMA0={2,2,1}",
                     f0 == {"cores": 2, "hp": 2, "vf": 1}, str(f0))
        report.check("拒绝终态 NUMA1={2,0,0}",
                     f1 == {"cores": 2, "hp": 0, "vf": 0}, str(f1))
        evs = vf_events(snap, o1["id"])
        has_claim = any(e["action"] == "claim" and e["resource_id"] == "numa0-vf0" for e in evs)
        has_return = any(e["action"] == "return" and e["resource_id"] == "numa0-vf0" for e in evs)
        report.check("VF 台账：O1 对 numa0-vf0 同时有领取与归还记录",
                     has_claim and has_return,
                     "; ".join(f"{e['action']}:{e['resource_id']}" for e in evs))

    o2_final = next(o for o in snap["orders"] if o["id"] == o2["id"])
    report.check("第二单 O2 终态保持 failed", o2_final["status"] == "failed",
                 o2_final["status"])
    result["o2_final_status"] = o2_final["status"]

    # 回执重复操作应冲突
    status2, payload2 = cli.resolve(o1["receipt_id"], branch)
    report.check("对已处理回执再次操作返回 409（防重复）", status2 == 409,
                 f"http={status2} error={payload2.get('error')}")
    report.branches[branch] = result
    return result


def run_zone_shortage(cli: Client, report: Report) -> None:
    print("\n========== 补充场景 C：总量够、单区不够（申请 3 核） ==========")
    snap = cli.reset()
    report.check("重置后总核数=4、单区上限=2",
                 sum(z["totals"]["cores"] for z in snap["zones"]) == 4
                 and all(z["totals"]["cores"] == 2 for z in snap["zones"]))
    order = cli.submit({"cores": 3, "hugepages": 0, "vf": False,
                        "policy": "reserve_first", "hold_receipt": False})
    print(f"   O? -> status={order['status']} zone={order['zone']}")
    print(f"   原因：{order['reason']}")
    report.check("3 核申请被拒（没有单区能提供 3 核）",
                 order["status"] == "failed" and order["zone"] is None,
                 order["status"])
    snap = cli.state()
    report.check("失败后库存不变（无资源被占用）",
                 free(snap, 0) == {"cores": 2, "hp": 2, "vf": 1}
                 and free(snap, 1) == {"cores": 2, "hp": 0, "vf": 0},
                 f"z0={free(snap, 0)} z1={free(snap, 1)}")

    # 同区可满足的对照：2 核 + 1 大页 → NUMA0 应准入
    ok_order = cli.submit({"cores": 2, "hugepages": 1, "vf": False,
                           "policy": "reserve_first", "hold_receipt": False})
    report.check("对照：2核+1大页可在 NUMA0 同区领齐并准入",
                 ok_order["status"] == "admitted" and ok_order["zone"] == 0,
                 f"{ok_order['status']} zone={ok_order['zone']}")


def run_after_receipt_contrast(cli: Client, report: Report) -> None:
    print("\n========== 补充场景 D：after_receipt 策略对照 ==========")
    cli.reset()
    o1 = cli.submit({"cores": 2, "hugepages": 2, "vf": True,
                     "policy": "after_receipt", "hold_receipt": True})
    print(f"   O1(after) -> {o1['status']} zone=NUMA{o1['zone']} receipt={o1['receipt_id']}")
    snap = cli.state()
    report.check("after_receipt 等待期：核/大页未扣（NUMA0 余 2核/2页）",
                 free(snap, 0) == {"cores": 2, "hp": 2, "vf": 0}, str(free(snap, 0)),
                 )
    report.check("after_receipt 等待期：VF 已由设备插件选定预留（NUMA0 VF 余 0）",
                 free(snap, 0)["vf"] == 0, str(free(snap, 0)))

    o2 = cli.submit({"cores": 2, "hugepages": 2, "vf": False,
                     "policy": "reserve_first", "hold_receipt": False})
    o2 = cli.wait_terminal(o2["id"])
    print(f"   O2(无VF) -> {o2['status']} zone=NUMA{o2['zone']}（回执等待期未占核/页，O2 可抢领）")
    report.check("O2 在 O1 回执等待期抢先在 NUMA0 准入",
                 o2["status"] == "admitted" and o2["zone"] == 0, o2["status"])

    status, payload = cli.resolve(o1["receipt_id"], "release")
    o1f = payload["order"]
    snap = payload["state"]
    print(f"   O1 放行后 -> {o1f['status']}")
    print(f"   说明：{o1f['reason']}")
    report.check("放行时 NUMA0 核/页已被 O2 拿走 → O1 分配失败",
                 o1f["status"] == "failed", o1f["status"])
    report.check("失败回滚：O1 的 VF 已归还（NUMA0 VF 余量恢复 1）",
                 free(snap, 0)["vf"] == 1 and o1f["resources"] == [],
                 f"z0={free(snap, 0)}")
    report.check("O2 的核/大页仍持有（NUMA0 核 0 / 页 0）",
                 free(snap, 0)["cores"] == 0 and free(snap, 0)["hp"] == 0,
                 str(free(snap, 0)))
    evs = vf_events(snap, o1["id"])
    report.check("VF 台账留下 O1 领取+归还",
                 any(e["action"] == "claim" for e in evs)
                 and any(e["action"] == "return" for e in evs),
                 "; ".join(f"{e['action']}" for e in evs))


def run_manual_reset_flow(cli: Client, report: Report) -> None:
    """演练页两处手动重置：列出清单 → 确认，以及确认期间的交错保护。"""
    print("\n========== 手动重置：列出清单 → 确认 ==========")
    snap = cli.reset()
    o_wait = cli.submit(O1)                       # 待回执并占资源
    o_admit = cli.submit({"cores": 1, "hugepages": 0, "vf": False,
                          "policy": "reserve_first"})   # 已准入
    o_fail = cli.submit({"cores": 3, "hugepages": 0, "vf": False,
                         "policy": "reserve_first"})    # 未占资源的失败单
    check_ids = (o_wait["id"], o_admit["id"], o_fail["id"])
    before_prep = cli.state()

    print("-- 第 1 步：恢复样例配置，列出将被清空的订单（不立即重置） --")
    plan, _ = cli.prepare_reset()
    print(f"   清单 {plan['plan_id']}：待回执 {[o['id'] for o in plan['waiting_orders']]}，"
          f"已准入 {[o['id'] for o in plan['admitted_orders']]}，"
          f"其他已办结 {plan['terminal_other_count']}")
    report.check("清单列出待回执单 O1 与已准入单",
                 [o["id"] for o in plan["waiting_orders"]] == [o_wait["id"]]
                 and [o["id"] for o in plan["admitted_orders"]] == [o_admit["id"]],
                 f"waiting={[o['id'] for o in plan['waiting_orders']]} "
                 f"admitted={[o['id'] for o in plan['admitted_orders']]}")
    report.check("清单标明目标样例配置 NUMA0=2核/2页/1VF",
                 [z["cores"] for z in plan["target_config"]] == [2, 2]
                 and (plan["target_config"][0]["hugepages"],
                      plan["target_config"][0]["vf"]) == (2, 1))
    report.check("清单还列出失败单数量（会一并清空）",
                 plan["terminal_other_count"] == 1,
                 str(plan["terminal_other_count"]))

    after_prep = cli.state()
    report.check("列出清单本身不删除任何订单/回执/库存/台账",
                 after_prep["orders"] == before_prep["orders"]
                 and after_prep["receipts"] == before_prep["receipts"]
                 and after_prep["zones"] == before_prep["zones"]
                 and after_prep["reset_count"] == before_prep["reset_count"]
                 and len(after_prep["ledger"]) == len(before_prep["ledger"]),
                 f"orders={len(after_prep['orders'])} reset_count={after_prep['reset_count']}")

    print("-- 列出清单后，另一窗口照常提交新申请（占资源） --")
    o_new = cli.submit({"cores": 1, "hugepages": 0, "vf": False,
                        "policy": "reserve_first"})
    report.check("列出清单后新申请照常被办结（已准入）",
                 o_new["status"] == "admitted", o_new["status"])
    before_confirm = cli.state()
    status, payload = cli.confirm_reset(plan["plan_id"])
    print(f"   确认旧清单 -> http={status} {payload.get('error')}")
    report.check("确认旧清单返回 409（新单占用资源，清单过期）", status == 409,
                 f"http={status}")
    report.check("过期确认后订单/库存/台账原样保留",
                 len(payload["state"]["orders"]) == len(before_confirm["orders"])
                 and payload["state"]["reset_count"] == before_confirm["reset_count"]
                 and payload["state"]["zones"] == before_confirm["zones"]
                 and len(payload["state"]["ledger"]) == len(before_confirm["ledger"]))
    fresh = payload.get("plan") or {}
    report.check("409 响应带回按最新状态重列的清单（含新单）",
                 fresh.get("plan_id") != plan["plan_id"]
                 and o_new["id"] in [o["id"] for o in fresh.get("admitted_orders", [])],
                 f"new_plan={fresh.get('plan_id')}")

    print("-- 值班员对新清单再确认：按选定样例配置重置 --")
    status, payload = cli.confirm_reset(fresh["plan_id"])
    report.check("确认新清单成功并清空订单/回执",
                 status == 200 and payload["state"]["orders"] == []
                 and payload["state"]["receipts"] == [],
                 f"http={status}")
    report.check("重置后库存为样例 NUMA0=2/2/1、NUMA1=2/0/0",
                 free(payload["state"], 0) == {"cores": 2, "hp": 2, "vf": 1}
                 and free(payload["state"], 1) == {"cores": 2, "hp": 0, "vf": 0})
    report.check("台账中记录“值班员确认后重置”",
                 payload["state"]["ledger"][-1]["action"] == "node_reset"
                 and "值班员确认" in payload["state"]["ledger"][-1]["detail"])

    print("-- 自定义配置同样两阶段：列出目标 → 确认 --")
    custom = [{"cores": 4, "hugepages": 8, "vf": 1}, {"cores": 4, "hugepages": 0, "vf": 0}]
    plan2, _ = cli.prepare_reset(custom)
    report.check("自定义配置清单展示目标配置而非当前配置",
                 plan2["target_config"][0]["hugepages"] == 8
                 and plan2["target_config"][1]["cores"] == 4)
    status, payload = cli.confirm_reset(plan2["plan_id"])
    report.check("确认后按自定义配置重置",
                 status == 200 and payload["state"]["config"][0]["hugepages"] == 8
                 and payload["state"]["config"][1]["vf"] == 0, f"http={status}")


def run_manual_reset_interleavings(cli: Client, report: Report) -> None:
    """列出清单后另一窗口处理回执 / 切新一轮时的保护。"""
    print("\n========== 手动重置与回执放行/拒绝、新一轮的交错 ==========")
    cli.reset()
    o1 = cli.submit(O1)                            # 待回执
    plan, _ = cli.prepare_reset()
    print("-- 列出清单后，另一窗口放行 O1 回执（待回执 → 已准入） --")
    status, payload = cli.resolve(o1["receipt_id"], "release")
    report.check("回执放行在清单列出后照常生效", status == 200
                 and payload["order"]["status"] == "admitted", f"http={status}")
    before = cli.state()
    status, payload = cli.confirm_reset(plan["plan_id"])
    report.check("确认旧清单返回 409（待回执单已转已准入）", status == 409, f"http={status}")
    report.check("订单/回执/库存/台账均保留（含 O1 持有的 VF 与准入记录）",
                 len(payload["state"]["orders"]) == len(before["orders"])
                 and payload["state"]["zones"] == before["zones"]
                 and len(payload["state"]["ledger"]) == len(before["ledger"]))
    fresh = payload["plan"]
    report.check("新清单把 O1 列为已准入、待回执列表为空",
                 [o["id"] for o in fresh["admitted_orders"]] == [o1["id"]]
                 and fresh["waiting_orders"] == [])
    status, payload = cli.confirm_reset(fresh["plan_id"])
    report.check("再次确认后重置生效", status == 200 and payload["state"]["orders"] == [])

    print("-- 列出清单后，另一窗口拒绝回执（资源归还、订单终态变化） --")
    cli.reset()
    o2 = cli.submit(O1)
    plan, _ = cli.prepare_reset()
    status, payload = cli.resolve(o2["receipt_id"], "reject")
    report.check("回执拒绝照常生效并归还资源",
                 status == 200 and payload["order"]["status"] == "receipt_rejected"
                 and free(payload["state"], 0) == {"cores": 2, "hp": 2, "vf": 1})
    before = cli.state()
    status, payload = cli.confirm_reset(plan["plan_id"])
    report.check("确认旧清单返回 409（回执状态已变化），台账保留",
                 status == 409
                 and len(payload["state"]["ledger"]) == len(before["ledger"]))

    print("-- 仅多出未占资源的失败单：原确认仍有效 --")
    cli.reset()
    plan, _ = cli.prepare_reset()
    failed = cli.submit({"cores": 3, "hugepages": 0, "vf": False,
                         "policy": "reserve_first"})
    report.check("新增申请因容量直接失败（未占资源）", failed["status"] == "failed")
    status, payload = cli.confirm_reset(plan["plan_id"])
    report.check("原清单确认成功（未因失败单作废）", status == 200, f"http={status}")
    report.check("确认结果标注新增失败单已随重置清空",
                 payload.get("failed_orders_added") == [failed["id"]],
                 str(payload.get("failed_orders_added")))

    print("-- 切到新一轮（容量与单号相同）：旧确认必须作废 --")
    cli.reset()
    cli.submit(O1)
    plan, _ = cli.prepare_reset()
    cli.reset()                                    # 另一窗口跑自动演练 / 立即重置
    o_same = cli.submit(O1)                        # 同样内容、同样单号 O1
    before = cli.state()
    status, payload = cli.confirm_reset(plan["plan_id"])
    print(f"   确认旧轮清单 -> http={status} {payload.get('error')}")
    report.check("新一轮即使容量/单号相同，旧清单确认返回 409", status == 409,
                 f"http={status}")
    report.check("新一轮提交的 O1 与台账保留，未被旧确认清掉",
                 len(payload["state"]["orders"]) == len(before["orders"])
                 and payload["state"]["orders"][0]["id"] == o_same["id"]
                 and len(payload["state"]["ledger"]) == len(before["ledger"]))
    report.check("409 提示指出已切换到新一轮",
                 "新一轮" in (payload.get("error") or ""))
    status, payload = cli.confirm_reset(payload["plan"]["plan_id"])
    report.check("按新清单确认后重置生效", status == 200 and payload["state"]["orders"] == [])


def run_api_negatives(cli: Client, report: Report) -> None:
    print("\n========== 接口负例 ==========")
    cli.reset()
    status, payload = cli._request("POST", "/api/orders",
                                   {"cores": 0, "hugepages": 0, "vf": False})
    report.check("非法核数 0 返回 400", status == 400, f"http={status} {payload.get('error')}")
    status, payload = cli._request("POST", "/api/orders",
                                   {"cores": 2, "hugepages": 2, "vf": True,
                                    "policy": "weird", "hold_receipt": True})
    report.check("非法策略返回 400", status == 400, f"http={status}")
    status, _ = cli._request("POST", "/api/receipts/NOPE/release", {})
    report.check("未知回执返回 404", status == 404, f"http={status}")
    status, payload = cli._request("POST", "/api/resets", {"zones": [{"cores": -1}]})
    report.check("非法自定义配置不生成重置清单、返回 400", status == 400,
                 f"http={status} {payload.get('error')}")
    status, payload = cli._request("POST", "/api/resets/P999/confirm", {})
    report.check("未知重置清单确认返回 404", status == 404, f"http={status}")
    status, health = cli._request("GET", "/api/health")
    report.check("健康检查 200 且 ok=true", status == 200 and health.get("ok") is True,
                 f"http={status}")


def main() -> int:
    parser = argparse.ArgumentParser(description="NUMA 准入演练端到端核对")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--json", default=None, help="把结构化结果写入该 JSON 文件")
    args = parser.parse_args()

    cli = Client(args.base_url)
    report = Report()
    print(f"目标服务：{args.base_url}")
    try:
        run_api_negatives(cli, report)
        run_script_branch(cli, report, "release")
        run_script_branch(cli, report, "reject")
        run_zone_shortage(cli, report)
        run_after_receipt_contrast(cli, report)
        run_manual_reset_flow(cli, report)
        run_manual_reset_interleavings(cli, report)
    except Exception as exc:  # 连接失败等
        print(f"\n[FATAL] 演练脚本无法继续：{type(exc).__name__}: {exc}")
        print("请先启动服务：python3 -m app.server  或  docker compose up --build")
        return 2

    print("\n================ 汇总 ================")
    total = len(report.checks)
    ok = sum(1 for c in report.checks if c["ok"])
    print(f"核对项 {ok}/{total} 通过")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"base_url": args.base_url, "passed": report.passed,
                       "ok": ok, "total": total,
                       "checks": report.checks, "branches": report.branches},
                      fh, ensure_ascii=False, indent=2)
        print(f"结构化报告已写入 {args.json}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
