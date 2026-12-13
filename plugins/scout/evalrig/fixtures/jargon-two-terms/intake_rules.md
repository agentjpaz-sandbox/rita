# Atlas intake rules (synthetic excerpt)
1. Verify the partner key in the URL; unknown key -> event rejected, reason `unattributed`.
2. Parse the payload; missing required fields -> `invalid`.
3. Group events by (partner, order id); a repeat of an order already turned into a lead -> `duplicate`.
4. Valid + attributed + not duplicate -> order becomes a lead and is queued for the funnel.
