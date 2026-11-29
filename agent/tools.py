"""Small, safe operator tools exposed by the AXON backend.

These tools deliberately return plans and drafts. They never send a message,
change a machine, or bypass owner/technician confirmation.
"""
from __future__ import annotations

from agent.planner import SUSPECTED, technician_worklist


TOOL_CATALOG = (
    {"name": "fleet_summary", "method": "GET", "path": "/fleet/summary", "mutates": False,
     "description": "Summarise the latest state of every registered machine."},
    {"name": "maintenance_plan", "method": "GET", "path": "/maintenance/plan", "mutates": False,
     "description": "Rank technician work across all registered shops."},
    {"name": "notification_draft", "method": "POST", "path": "/agent/proposals/{proposal_id}/notification-draft", "mutates": False,
     "description": "Create an approval-aware message draft without sending it."},
)


def tool_catalog() -> list[dict]:
    return [dict(item) for item in TOOL_CATALOG]


def fleet_summary(registry: dict, store) -> dict:
    """Return a compact fleet view suitable for a dashboard or API client."""
    assets = [asset for shop in registry.get("shops", []) for asset in shop.get("assets", [])]
    rows = []
    for asset in assets:
        asset_id = asset["asset_id"]
        latest = next(iter(store.diagnostics(asset_id, 1)), None)
        proposal = next((item for item in store.proposals(asset_id) if item["state"] != "closed"), None)
        status = (latest or {}).get("status")
        if proposal and proposal.get("urgency") == "urgent":
            attention = "urgent"
        elif proposal:
            attention = "plan_repair"
        elif status in SUSPECTED:
            attention = "watch"
        elif latest is None:
            attention = "no_data"
        else:
            attention = "normal"
        rows.append({"asset_id": asset_id, "label": asset.get("label") or asset_id,
                     "latest_status": status, "latest_timestamp": (latest or {}).get("timestamp"),
                     "attention": attention, "proposal_id": (proposal or {}).get("proposal_id")})
    counts = {key: sum(row["attention"] == key for row in rows)
              for key in ("urgent", "plan_repair", "watch", "normal", "no_data")}
    return {"machines": sorted(rows, key=lambda row: (row["attention"] not in {"urgent", "plan_repair", "watch"}, row["label"])),
            "counts": counts, "total": len(rows)}


def maintenance_plan(registry: dict, store) -> dict:
    """Rank all technician worklists without creating or sending work orders."""
    plans = []
    for technician in registry.get("technicians", []):
        technician_id = technician.get("technician_id")
        assets = [asset["asset_id"] for shop in registry.get("shops", [])
                  if shop.get("technician_id") == technician_id
                  for asset in shop.get("assets", [])]
        latest = {asset_id: next(iter(store.diagnostics(asset_id, 1)), None) for asset_id in assets}
        proposals = {asset_id: store.proposals(asset_id) for asset_id in assets}
        plans.append({"technician_id": technician_id, "technician_name": technician.get("name"),
                      "machines": technician_worklist(registry, technician_id, latest, proposals)})
    return {"technicians": plans}


def notification_draft(proposal: dict, channel: str) -> dict:
    """Build a human-reviewable draft for one proposal; never deliver it."""
    if channel == "owner":
        text = proposal["owner_message"]["text"]
        recipient_id = None
    else:
        step_name = "request_technician" if channel == "technician" else "check_part" if channel == "dealer" else None
        if step_name is None:
            raise ValueError("channel must be owner, technician, or dealer")
        step = next(item for item in proposal["steps"] if item["step"] == step_name)
        text, recipient_id = step["draft"], step.get("recipient_id")
    return {"proposal_id": proposal["proposal_id"], "channel": channel, "recipient_id": recipient_id,
            "text": text, "delivery": "draft_only", "requires_owner_approval": True,
            "machine_control": "never"}
