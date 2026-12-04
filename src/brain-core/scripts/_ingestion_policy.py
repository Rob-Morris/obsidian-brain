"""Release policy shared by ingestion discovery, preparation and writes."""

# Ingestion is unfinished. Re-enabling it requires a Core source change.
INGESTION_ENABLED = False
INGESTION_DISABLED_MESSAGE = "Automated ingestion is disabled. Use explicit artefact creation or editing."


def require_ingestion_enabled():
    """Refuse ingestion when this Core build has it disabled."""
    if not INGESTION_ENABLED:
        raise ValueError(INGESTION_DISABLED_MESSAGE)
