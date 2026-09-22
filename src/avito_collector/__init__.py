__version__ = "3.6.0"
DB_SCHEMA_VERSION = 5
EXPORT_SCHEMA_VERSION = "2.0"
# Extraction/quality semantics changed materially in 3.5 after the second five-seller mass
# validation. Older authoritative snapshots are preserved but never compared across this
# boundary; the first eligible 3.5 snapshot establishes a new baseline.
EXTRACTION_SEMANTIC_VERSION = "3.5.0"
BUILD_ID = "2026-09-22-clean-v3.6.0-cdp-browser-transport"
