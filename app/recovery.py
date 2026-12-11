"""Read-only runtime audit. Never accepts SQL, modifies schema or creates users."""
import os
from sqlalchemy import inspect, text
from app.database import engine, Base


def read_only_enabled():
    return os.getenv("APP_READ_ONLY", "true").strip().lower() != "false"


def database_audit(include_counts=True):
    from app import models  # register expected tables; does not create them
    tasks_enabled = os.getenv("IMPERIAL_TASKS_ENABLED", "").strip().lower() == "true"
    dev_work_enabled = os.getenv("DEV_COORDINATOR_CAPTURE_ENABLED", "").strip().lower() == "true"
    leads_enabled = os.getenv("SERVICE_LEADS_ENABLED", "").strip().lower() == "true"
    local_node_enabled = os.getenv("LOCAL_NODE_ENABLED", "").strip().lower() == "true"
    agent_api_enabled = os.getenv("AGENT_API_ENABLED", "").strip().lower() == "true"
    bank_feed_enabled = bool(os.getenv("PLAID_CLIENT_ID", "").strip() and os.getenv("PLAID_SECRET", "").strip())
    referrals_enabled = os.getenv("REFERRALS_ENABLED", "").strip().lower() == "true"
    uhaul_enabled = os.getenv("UHAUL_ENABLED", "").strip().lower() == "true"
    port_times_enabled = os.getenv("PORT_TIMES_ENABLED", "").strip().lower() == "true"
    from app import mail_model
    if leads_enabled:
        from app import lead_model  # noqa: F401; only audit new tables after enablement
    result = {"connected": False, "driver": engine.url.get_backend_name(),
              "host": engine.url.host or "local", "database": engine.url.database,
              "missing_tables": [], "missing_columns": {}, "tables": {}}
    try:
        with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn.execute(text("SET TRANSACTION READ ONLY"))
                conn.execute(text("SET LOCAL statement_timeout = '3000ms'"))
            conn.execute(text("SELECT 1"))
            result["connected"] = True
            schema = inspect(conn)
            existing = set(schema.get_table_names())
            for name, model in sorted(Base.metadata.tables.items()):
                if not tasks_enabled and name in ("imperial_tasks", "imperial_task_audit"):
                    continue  # WIP task schema intentionally absent until approved migration
                if not dev_work_enabled and name in ("dev_work_jobs", "dev_work_events"):
                    continue  # Coordinator tables are uncreated until separately approved migration
                if not leads_enabled and name in ("service_leads", "service_lead_audit"):
                    continue  # WIP lead schema intentionally absent until approved migration
                if not local_node_enabled and name in ("diagnostic_reviews", "diagnostic_review_events", "local_node_heartbeats"):
                    continue  # Local Node tables are uncreated until separately approved migration
                if not agent_api_enabled and name in ("agent_keys", "agent_actions"):
                    continue  # Assistant key tables are uncreated until separately approved migration
                if not bank_feed_enabled and name in ("bank_links", "bank_accounts", "bank_transactions"):
                    continue  # Bank feed tables are expected only once its Plaid keys are set
                if not referrals_enabled and name in ("referral_codes", "referrals", "customer_credits"):
                    continue  # Referral tables are uncreated until separately approved migration
                if not uhaul_enabled and name in ("uhaul_requests", "uhaul_payments"):
                    continue  # U-Haul tables are uncreated until separately approved migration
                if not port_times_enabled and name in ("job_trips", "phone_links"):
                    continue  # Port-to-port tables are uncreated until separately approved migration
                if name == "push_subscriptions" and not os.getenv("VAPID_PRIVATE_KEY", "").strip():
                    continue  # Phone alert table is uncreated until its approved migration; keys go on after
                if name == "push_keys":
                    continue  # Optional: only needed for the server-made phone alert key (its own approved migration)
                if not mail_model.enabled() and name in mail_model.TABLES:
                    continue  # Email inbox tables are uncreated until separately approved migration
                if name == "job_report_items" and name not in existing:
                    continue  # Repair report: the app shows no report until its approved migration is applied
                if name not in existing:
                    result["missing_tables"].append(name)
                    continue
                columns = {c["name"] for c in schema.get_columns(name)}
                missing = sorted(set(model.columns.keys()) - columns)
                if missing:
                    result["missing_columns"][name] = missing
                if include_counts:
                    # Table name is from application metadata, never request input.
                    quoted = conn.dialect.identifier_preparer.quote(name)
                    result["tables"][name] = {"rows": conn.execute(text(f"SELECT COUNT(*) FROM {quoted}")).scalar_one()}
            conn.rollback()
    except Exception as exc:
        # Credentials, connection strings and database error text never enter logs.
        result["error_type"] = type(exc).__name__
    return result
