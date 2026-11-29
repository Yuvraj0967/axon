"""Axon FastAPI backend: validated LoRa-gateway ingest, storage, and command API."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json, logging, math, os
from pathlib import Path
import sys
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")
from shared.health import compute_health
from shared.diagnosis import diagnosis_from_probabilities, unavailable_diagnosis
from ml.bearing.bundle import BearingBundleError, load_bearing_bundle
from ml.bearing.taxonomy import public_taxonomy
from backend.costs import estimate_cost
from backend.knowledge import search_documents
from backend.paderborn_replay import PaderbornReplayError, catalog as paderborn_catalog, read_window as read_paderborn_window, waveform_preview
from ml.bearing.signal import engineered_features
from agent.planner import FINDINGS, apply_decision, evaluate_asset, record_finding, technician_worklist
from agent.registry import RegistryError, load_registry
from agent.tools import fleet_summary, maintenance_plan, notification_draft, tool_catalog

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("axon.backend")


class Telemetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ts: datetime
    temp: float
    vibration: float
    current: float

    @field_validator("temp", "vibration", "current")
    @classmethod
    def finite(cls, value):
        if not -1_000_000 < value < 1_000_000:
            raise ValueError("sensor value is out of range")
        return value


class Alert(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ts: datetime
    type: str = Field(min_length=1, max_length=64)
    score: float


class DiagnosticEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1, max_length=64)
    timestamp: datetime
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    component_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    fault_class: str | None = Field(default=None, max_length=64)
    fault_location: str | None = Field(default=None, max_length=64)
    confidence: float | None = Field(default=None, ge=0, le=1)
    confidence_calibrated: bool
    status: str = Field(min_length=1, max_length=64)
    evidence: list[dict] = Field(default_factory=list)
    alternative_hypotheses: list[dict] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    recommended_confirmation_tests: list[str] = Field(default_factory=list)
    repair_reference_ids: list[str] = Field(default_factory=list)
    cost_estimate_id: str | None = None
    model_version: str | None = None
    requires_technician_confirmation: bool
    simulated: bool


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    action: Literal["slow_down", "shutdown", "resume"]
    issued_by: str = Field(default="operator", min_length=1, max_length=64)


class DiagnosticRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    component_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    signal: list[float] = Field(min_length=16, max_length=262_144)
    sampling_frequency_hz: float = Field(gt=0, le=1_000_000)


class PaderbornReplayRequest(BaseModel):
    """A user-selected historical laboratory window, never a live Pi event."""
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    recording_id: str = Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_-]+$")
    window_index: int = Field(ge=0, le=100_000)
    component_id: str = Field(default="bearing-drive-end", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    save_result: bool = False


class CostEstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_items: list[dict] = Field(default_factory=list, max_length=100)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    tax_rate: float | None = Field(default=None, ge=0, le=1)
    labour_hours: float | None = Field(default=None, ge=0)
    labour_rate: float | None = Field(default=None, ge=0)


class TechnicianConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1, max_length=64)
    technician_id: str = Field(min_length=1, max_length=128)
    decision: Literal["confirmed", "rejected", "inspection_recorded", "repair_outcome_recorded"]
    confirmed_fault_class: str | None = Field(default=None, max_length=64)
    notes: str | None = Field(default=None, max_length=2_000)


class OwnerDecision(BaseModel):
    """The owner's answer to one step of a repair proposal."""
    model_config = ConfigDict(extra="forbid")
    step: Literal["all", "request_technician", "check_part"] = "all"
    decision: Literal["approve", "not_now"]
    decided_by: str = Field(default="owner", min_length=1, max_length=128)


class NotificationDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: Literal["owner", "technician", "dealer"]


class TechnicianFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    technician_id: str = Field(min_length=1, max_length=128)
    finding: Literal[FINDINGS]
    notes: str | None = Field(default=None, max_length=2_000)


class AgentEvaluation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class MemoryStore:
    """Bounded storage for tests and explicit local development mode."""
    def __init__(self):
        self.readings_by_machine, self.alerts_by_machine, self.commands_by_machine = {}, {}, {}
        self.diagnostics_by_asset, self.technician_feedback = {}, []
        self.proposals_by_id = {}

    def write_telemetry(self, reading):
        values = self.readings_by_machine.setdefault(reading.machine_id, [])
        values.append(reading.model_dump(mode="json")); del values[:-10_000]

    def write_alert(self, alert):
        values = self.alerts_by_machine.setdefault(alert.machine_id, [])
        values.append(alert.model_dump(mode="json")); del values[:-1_000]

    def write_command(self, command, delivery_status):
        values = self.commands_by_machine.setdefault(command.machine_id, [])
        item = command.model_dump() | {"created": datetime.now(timezone.utc).isoformat(), "delivery_status": delivery_status}
        values.append(item); del values[:-1_000]

    def machines(self):
        return sorted(set(self.readings_by_machine) | set(self.alerts_by_machine) | set(self.commands_by_machine) | set(self.diagnostics_by_asset))

    def readings(self, machine_id, minutes):
        cutoff = datetime.now(timezone.utc).timestamp() - minutes * 60
        return [r for r in self.readings_by_machine.get(machine_id, []) if datetime.fromisoformat(r["ts"]).timestamp() >= cutoff]

    def alerts(self, machine_id): return list(reversed(self.alerts_by_machine.get(machine_id, [])[-50:]))
    def commands(self, machine_id): return list(reversed(self.commands_by_machine.get(machine_id, [])[-20:]))

    def write_diagnostic(self, diagnostic):
        values = self.diagnostics_by_asset.setdefault(diagnostic["asset_id"], [])
        if any(item["event_id"] == diagnostic["event_id"] for item in values):
            return
        values.append(diagnostic); del values[:-1_000]

    def diagnostics(self, asset_id, limit=50): return list(reversed(self.diagnostics_by_asset.get(asset_id, [])[-limit:]))
    def write_feedback(self, feedback): self.technician_feedback.append(feedback); del self.technician_feedback[:-1_000]
    def write_proposal(self, proposal): self.proposals_by_id[proposal["proposal_id"]] = proposal
    def proposal(self, proposal_id): return self.proposals_by_id.get(proposal_id)

    def proposals(self, asset_id=None):
        items = [item for item in self.proposals_by_id.values() if asset_id is None or item["asset_id"] == asset_id]
        return sorted(items, key=lambda item: item["created"], reverse=True)


class ExternalStore:
    """InfluxDB telemetry and PostgreSQL alert/command persistence for Docker mode."""
    def __init__(self):
        import psycopg2
        from influxdb_client import InfluxDBClient
        from influxdb_client.client.write_api import SYNCHRONOUS

        self.bucket, self.org = os.getenv("INFLUX_BUCKET", "telemetry"), os.getenv("INFLUX_ORG", "axon")
        self.influx = InfluxDBClient(url=os.getenv("INFLUX_URL", "http://localhost:8086"), token=os.environ["INFLUX_TOKEN"], org=self.org)
        self.write_api, self.query_api = self.influx.write_api(write_options=SYNCHRONOUS), self.influx.query_api()
        self.pg = psycopg2.connect(host=os.getenv("POSTGRES_HOST", "localhost"), port=int(os.getenv("POSTGRES_PORT", "5432")), dbname=os.getenv("POSTGRES_DB", "axon"), user=os.getenv("POSTGRES_USER", "axon"), password=os.environ["POSTGRES_PASSWORD"])
        self.pg.autocommit = True
        with self.pg.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS alerts (id SERIAL PRIMARY KEY, machine_id TEXT, ts TIMESTAMPTZ, type TEXT, score DOUBLE PRECISION)")
            cur.execute("CREATE TABLE IF NOT EXISTS commands (id SERIAL PRIMARY KEY, machine_id TEXT, action TEXT, issued_by TEXT, created TIMESTAMPTZ DEFAULT now(), delivery_status TEXT)")
            cur.execute("CREATE TABLE IF NOT EXISTS diagnostic_events (id SERIAL PRIMARY KEY, event_id TEXT UNIQUE, asset_id TEXT, created TIMESTAMPTZ DEFAULT now(), payload JSONB NOT NULL)")
            cur.execute("CREATE TABLE IF NOT EXISTS technician_feedback (id SERIAL PRIMARY KEY, event_id TEXT, created TIMESTAMPTZ DEFAULT now(), payload JSONB NOT NULL)")
            cur.execute("CREATE TABLE IF NOT EXISTS asset_registry (asset_id TEXT PRIMARY KEY)")
            cur.execute("CREATE TABLE IF NOT EXISTS agent_proposals (proposal_id TEXT PRIMARY KEY, asset_id TEXT, created TIMESTAMPTZ DEFAULT now(), payload JSONB NOT NULL)")

    def write_telemetry(self, reading):
        point = Point("telemetry").tag("machine_id", reading.machine_id).field("temp", reading.temp).field("vibration", reading.vibration).field("current", reading.current).time(reading.ts)
        self.write_api.write(bucket=self.bucket, record=point)
        with self.pg.cursor() as cur:
            cur.execute("INSERT INTO asset_registry (asset_id) VALUES (%s) ON CONFLICT DO NOTHING", (reading.machine_id,))

    def write_alert(self, alert):
        with self.pg.cursor() as cur: cur.execute("INSERT INTO alerts (machine_id, ts, type, score) VALUES (%s,%s,%s,%s)", (alert.machine_id, alert.ts, alert.type, alert.score))

    def write_command(self, command, delivery_status):
        with self.pg.cursor() as cur: cur.execute("INSERT INTO commands (machine_id, action, issued_by, delivery_status) VALUES (%s,%s,%s,%s)", (command.machine_id, command.action, command.issued_by, delivery_status))

    def machines(self):
        with self.pg.cursor() as cur:
            cur.execute("SELECT asset_id FROM asset_registry UNION SELECT machine_id FROM alerts UNION SELECT machine_id FROM commands UNION SELECT asset_id FROM diagnostic_events ORDER BY 1")
            return [row[0] for row in cur.fetchall() if row[0]]

    def readings(self, machine_id, minutes):
        def flux_string(value):
            return str(value).replace("\\", "\\\\").replace('"', '\\"')

        query = f'''from(bucket: "{flux_string(self.bucket)}") |> range(start: -{minutes}m) |> filter(fn: (r) => r._measurement == "telemetry" and r.machine_id == "{flux_string(machine_id)}") |> pivot(rowKey:["_time"], columnKey:["_field"], valueColumn:"_value")'''
        rows = []
        for table in self.query_api.query(query):
            for record in table.records: rows.append({"ts": record.get_time().isoformat(), "temp": record.values.get("temp"), "vibration": record.values.get("vibration"), "current": record.values.get("current")})
        return sorted(rows, key=lambda row: row["ts"])

    def alerts(self, machine_id):
        with self.pg.cursor() as cur:
            cur.execute("SELECT machine_id, ts, type, score FROM alerts WHERE machine_id=%s ORDER BY id DESC LIMIT 50", (machine_id,))
            return [{"machine_id":a, "ts":b.isoformat(), "type":c, "score":d} for a,b,c,d in cur.fetchall()]

    def commands(self, machine_id):
        with self.pg.cursor() as cur:
            cur.execute("SELECT machine_id, action, issued_by, created, delivery_status FROM commands WHERE machine_id=%s ORDER BY id DESC LIMIT 20", (machine_id,))
            return [{"machine_id":a, "action":b, "issued_by":c, "created":d.isoformat(), "delivery_status":e} for a,b,c,d,e in cur.fetchall()]

    def write_diagnostic(self, diagnostic):
        with self.pg.cursor() as cur: cur.execute("INSERT INTO diagnostic_events (event_id, asset_id, payload) VALUES (%s,%s,%s) ON CONFLICT (event_id) DO NOTHING", (diagnostic["event_id"], diagnostic["asset_id"], json.dumps(diagnostic)))

    def diagnostics(self, asset_id, limit=50):
        with self.pg.cursor() as cur:
            cur.execute("SELECT payload FROM diagnostic_events WHERE asset_id=%s ORDER BY id DESC LIMIT %s", (asset_id, limit))
            return [item[0] for item in cur.fetchall()]

    def write_feedback(self, feedback):
        with self.pg.cursor() as cur: cur.execute("INSERT INTO technician_feedback (event_id, payload) VALUES (%s,%s)", (feedback["event_id"], json.dumps(feedback)))

    def write_proposal(self, proposal):
        with self.pg.cursor() as cur: cur.execute("INSERT INTO agent_proposals (proposal_id, asset_id, payload) VALUES (%s,%s,%s) ON CONFLICT (proposal_id) DO UPDATE SET payload = EXCLUDED.payload", (proposal["proposal_id"], proposal["asset_id"], json.dumps(proposal)))

    def proposal(self, proposal_id):
        with self.pg.cursor() as cur:
            cur.execute("SELECT payload FROM agent_proposals WHERE proposal_id=%s", (proposal_id,))
            row = cur.fetchone()
            return row[0] if row else None

    def proposals(self, asset_id=None):
        with self.pg.cursor() as cur:
            if asset_id is None: cur.execute("SELECT payload FROM agent_proposals ORDER BY created DESC LIMIT 500")
            else: cur.execute("SELECT payload FROM agent_proposals WHERE asset_id=%s ORDER BY created DESC LIMIT 100", (asset_id,))
            return [item[0] for item in cur.fetchall()]


@lru_cache(maxsize=1)
def bearing_bundle():
    return load_bearing_bundle(Path(os.getenv("AXON_BEARING_MODEL_DIR", PROJECT_ROOT / "ml" / "artifacts" / "bearing" / "active")))


def create_app(store=None, registry=None):
    """Create the REST ingestion API used by the LoRa gateway.

    LoRa packets terminate at the Raspberry Pi/gateway. The gateway validates
    and de-duplicates their compact binary frames, then posts typed records to
    this API; the backend does not open a radio or a message-broker connection.
    """
    if store is None:
        store = ExternalStore() if os.getenv("AXON_STORAGE_MODE", "memory") == "external" else MemoryStore()

    def shop_registry():
        if registry is not None:
            return registry
        try:
            return load_registry()
        except RegistryError as exc:
            raise HTTPException(status_code=500, detail=f"shop registry is invalid: {exc}") from exc

    def run_agent(asset_id):
        """One agent pass: raise, refresh or leave alone the repair proposal for a machine."""
        action, proposal = evaluate_asset(shop_registry(), asset_id, store.diagnostics(asset_id, 200), store.proposals(asset_id))
        if action in {"proposal_created", "proposal_raised_again"}:
            store.write_proposal(proposal)
        return {"action": action, "proposal": proposal}

    def open_proposal_or_404(proposal_id):
        proposal = store.proposal(proposal_id)
        if proposal is None:
            raise HTTPException(status_code=404, detail="repair proposal not found")
        return proposal

    app = FastAPI(title="Axon Backend", version="1.1.0")
    @app.get("/ready")
    def ready(): return {"status": "ready", "transport": "lora_gateway_http", "storage": type(store).__name__}
    @app.get("/tools")
    def tools(): return {"tools": tool_catalog(), "safety": {"machine_control": "never", "outbound_messaging": "drafts_only"}}
    @app.get("/fleet/summary")
    def fleet(): return fleet_summary(shop_registry(), store)
    @app.get("/maintenance/plan")
    def maintenance(): return maintenance_plan(shop_registry(), store)
    @app.get("/machines")
    def machines(): return store.machines()
    @app.get("/diagnostics/assets")
    def diagnostic_assets(): return store.machines()
    @app.get("/readings")
    def readings(machine_id: str = Query("M1", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"), minutes: int = Query(5, ge=1, le=1440)): return store.readings(machine_id, minutes)
    @app.get("/alerts")
    def alerts(machine_id: str = Query("M1", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")): return store.alerts(machine_id)
    @app.get("/health")
    def health(machine_id: str = Query("M1", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")): return compute_health(store.readings(machine_id, 5), len(store.alerts(machine_id)[:10]))
    @app.get("/commands")
    def commands(machine_id: str = Query("M1", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")): return store.commands(machine_id)
    @app.post("/command")
    def command(payload: Command):
        raise HTTPException(status_code=501, detail="Machine control is unavailable: this deployment supports diagnostic uplink only; no LoRa command receiver is installed.")
    @app.post("/ingest/telemetry")
    def ingest_telemetry(payload: Telemetry):
        store.write_telemetry(payload)
        return {"status": "accepted", "machine_id": payload.machine_id}
    @app.post("/ingest/alert")
    def ingest_alert(payload: Alert):
        store.write_alert(payload)
        return {"status": "accepted", "machine_id": payload.machine_id}
    @app.post("/ingest/diagnostic")
    def ingest_diagnostic(payload: DiagnosticEvent):
        store.write_diagnostic(payload.model_dump(mode="json"))
        # The agent reacts to each new result, but a problem in the agent must
        # never cost the gateway its acknowledgement of a stored diagnostic.
        try:
            agent_action = run_agent(payload.asset_id)["action"]
        except Exception as exc:  # noqa: BLE001 - ingest must stay reliable
            log.warning("agent pass failed for %s: %s", payload.asset_id, exc)
            agent_action = "agent_unavailable"
        return {"status": "accepted", "event_id": payload.event_id, "asset_id": payload.asset_id, "agent": agent_action}
    @app.get("/diagnostics/taxonomy")
    def diagnostic_taxonomy(): return {"version": "axon-bearing-taxonomy-v1", "faults": public_taxonomy()}
    @app.get("/diagnostics/model-status")
    def diagnostic_model_status():
        try:
            bundle = bearing_bundle()
            return {"available": True, "model_version": bundle.metadata["model_version"], "kind": bundle.metadata["kind"], "input_contract": bundle.metadata["input_contract"]}
        except BearingBundleError as exc:
            return {"available": False, "status": "MODEL_UNAVAILABLE", "reason": str(exc)}
    @app.get("/diagnostics/paderborn/catalog")
    def paderborn_dataset_catalog():
        """Expose only local, fact-sheet-labelled recordings for dashboard replay."""
        try:
            return paderborn_catalog()
        except PaderbornReplayError as exc:
            return {"available": False, "reason": str(exc), "records": []}
    @app.post("/diagnostics/paderborn/replay")
    def replay_paderborn_window(payload: PaderbornReplayRequest):
        """Classify a selected historical Paderborn vibration window.

        Previews are read-only by default. An operator can explicitly save a
        result for auditability; saved records remain marked as dataset replays
        so they cannot be confused with a live LoRa result.
        """
        try:
            record, signal, sampling_frequency = read_paderborn_window(payload.recording_id, payload.window_index)
        except PaderbornReplayError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            bundle = bearing_bundle()
            contract = bundle.metadata["input_contract"]
            expected_samples = int(contract["window_samples"])
            expected_frequency = float(contract["sampling_frequency_hz"])
            if signal.size != expected_samples or not math.isclose(sampling_frequency, expected_frequency, rel_tol=0, abs_tol=1e-6):
                raise ValueError(
                    f"dataset window contract is {signal.size} samples at {sampling_frequency:g} Hz, "
                    f"but the deployed model requires {expected_samples} samples at {expected_frequency:g} Hz"
                )
            probabilities = bundle.probabilities(signal, sampling_frequency)
            features = engineered_features(signal, sampling_frequency)
        except BearingBundleError as exc:
            raise HTTPException(status_code=503, detail=f"bearing model unavailable: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        dataset_context = record | {
            "window_index": payload.window_index,
            "window_samples": int(signal.size),
            "replay_kind": "historical_paderborn_dataset",
        }
        evidence = [{
            "kind": "vibration_window",
            "source": "paderborn_dataset_replay",
            "transport": "local_http",
            "historical_replay": True,
            "sampling_frequency_hz": sampling_frequency,
            "samples": int(signal.size),
            "recording_id": record["recording_id"],
            "bearing_id": record["bearing_id"],
            "operating_condition": record["operating_condition"],
            "documented_fault_class": record["fault_class"],
            "documented_fault_location": record["fault_location"],
            "damage_type": record["damage_type"],
            "label_source": record["label_source"],
            "license_id": record["license_id"],
        }]
        diagnostic = diagnosis_from_probabilities(
            payload.asset_id,
            payload.component_id,
            probabilities,
            bundle.metadata["model_version"],
            evidence=evidence,
        )
        diagnostic["simulated"] = True
        diagnostic["dataset_context"] = dataset_context
        if payload.save_result:
            store.write_diagnostic(diagnostic)
        return {
            "diagnostic": diagnostic,
            "dataset": dataset_context,
            "waveform": waveform_preview(signal),
            "features": features,
            "saved": payload.save_result,
        }
    @app.post("/diagnostics/infer")
    def diagnostic_infer(payload: DiagnosticRequest):
        try:
            bundle = bearing_bundle()
            probabilities = bundle.probabilities(payload.signal, payload.sampling_frequency_hz)
            diagnostic = diagnosis_from_probabilities(payload.asset_id, payload.component_id, probabilities, bundle.metadata["model_version"], evidence=[{"kind": "vibration_window", "source": "manual_csv_replay", "transport": "http", "sampling_frequency_hz": payload.sampling_frequency_hz, "samples": len(payload.signal)}])
        except BearingBundleError as exc:
            diagnostic = unavailable_diagnosis(payload.asset_id, payload.component_id, str(exc))
        except ValueError as exc:
            diagnostic = unavailable_diagnosis(payload.asset_id, payload.component_id, str(exc), status="SENSOR_DATA_INVALID")
        store.write_diagnostic(diagnostic)
        return diagnostic
    @app.get("/diagnostics/history")
    def diagnostic_history(asset_id: str = Query(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"), limit: int = Query(50, ge=1, le=200)):
        return store.diagnostics(asset_id, limit)
    @app.post("/diagnostics/technician-confirmation")
    def technician_confirmation(payload: TechnicianConfirmation):
        feedback = payload.model_dump() | {"timestamp": datetime.now(timezone.utc).isoformat()}
        store.write_feedback(feedback)
        return {"status": "recorded", "event_id": payload.event_id, "technician_id": payload.technician_id}
    @app.get("/shops")
    def shops():
        """Shops, machines, technicians and dealers known to the agent."""
        return shop_registry()
    @app.post("/agent/evaluate")
    def agent_evaluate(payload: AgentEvaluation):
        """Run the agent for one machine now. It also runs on every ingested diagnostic."""
        return run_agent(payload.asset_id)
    @app.get("/agent/proposals")
    def agent_proposals(asset_id: str | None = Query(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"), shop_id: str | None = Query(default=None, max_length=128), include_closed: bool = False):
        items = store.proposals(asset_id)
        return [item for item in items if (include_closed or item["state"] != "closed") and (shop_id is None or item["shop_id"] == shop_id)]
    @app.post("/agent/proposals/{proposal_id}/decision")
    def agent_decision(proposal_id: str, payload: OwnerDecision):
        """Owner approval, step by step. Nothing is released without it, and AXON never controls a machine."""
        proposal = open_proposal_or_404(proposal_id)
        try:
            proposal = apply_decision(proposal, payload.step, payload.decision, payload.decided_by)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        store.write_proposal(proposal)
        return proposal
    @app.post("/agent/proposals/{proposal_id}/notification-draft")
    def proposal_notification_draft(proposal_id: str, payload: NotificationDraftRequest):
        proposal = open_proposal_or_404(proposal_id)
        try:
            return notification_draft(proposal, payload.channel)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    @app.post("/agent/proposals/{proposal_id}/finding")
    def agent_finding(proposal_id: str, payload: TechnicianFinding):
        """Close a proposal with the technician's finding and note what it means for the machine's baseline."""
        proposal = open_proposal_or_404(proposal_id)
        if proposal["state"] == "closed":
            raise HTTPException(status_code=409, detail="this proposal is already closed")
        proposal = record_finding(proposal, payload.technician_id, payload.finding, payload.notes)
        store.write_proposal(proposal)
        store.write_feedback({"event_id": proposal["assessment"]["evidence_event_ids"][0], "proposal_id": proposal_id, "technician_id": payload.technician_id,
                              "decision": "repair_outcome_recorded", "confirmed_fault_class": None, "notes": payload.notes,
                              "finding": payload.finding, "timestamp": proposal["updated"]})
        return proposal
    @app.get("/technician/worklist")
    def worklist(technician_id: str = Query(..., min_length=1, max_length=128)):
        """Every machine this technician serves across shops, most pressing first."""
        current = shop_registry()
        assets = [asset["asset_id"] for shop in current.get("shops", []) if shop.get("technician_id") == technician_id for asset in shop.get("assets", [])]
        latest = {asset_id: next(iter(store.diagnostics(asset_id, 1)), None) for asset_id in assets}
        return {"technician_id": technician_id, "example_data": bool(current.get("example_data")),
                "machines": technician_worklist(current, technician_id, latest, {asset_id: store.proposals(asset_id) for asset_id in assets})}
    @app.post("/cost-estimates")
    def cost_estimate(payload: CostEstimateRequest): return estimate_cost(**payload.model_dump())
    @app.get("/repair-documents/search")
    def repair_documents(query: str = Query(..., min_length=2, max_length=200), equipment_model: str | None = Query(default=None, max_length=128)):
        documents = search_documents(PROJECT_ROOT / "config" / "repair_documents.json", query, equipment_model)
        return {"documents": documents, "status": "available" if documents else "unavailable", "reason": None if documents else "No applicable, authorized document is configured."}
    return app


app = create_app()
