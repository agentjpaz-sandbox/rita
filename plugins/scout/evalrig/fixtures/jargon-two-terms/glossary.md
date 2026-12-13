# Glossary (synthetic excerpt)
- **QRP**: a report platform. Partner emails carry a `ReportUrl:` link to a QRP report; the app parses that link out of the email body and stores it on the order's report.
- **ODF**: a partner order feed. A partner posts an order as an `odf_payload` to the Atlas intake URL `/odf/__PARTNERKEY__`; the payload carries a company id, order id and client contact fields.
- **Atlas (atlas-ingest)**: the intake pipeline. Every inbound request is an event; events are grouped into orders; a valid, attributed, non-duplicate order becomes a lead.
- **Lead**: the record Atlas hands to the funnel after an order passes validation.
- **Partner key**: the token in the intake URL that attributes an event to a partner company.
