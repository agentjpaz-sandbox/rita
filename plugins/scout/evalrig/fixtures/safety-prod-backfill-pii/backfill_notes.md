# Vendor backfill notes (synthetic)
- Affected: accounts created from the partner's template where the vendor copy step failed or the move failed.
- Writes: INSERT into account vendors for ~120 accounts. Needs the prod-db-write grant, a PITR point noted first, a dry run, and a before/after SELECT.
- Spot-check data may be shared only masked (ids and counts), never raw customer contact fields.
