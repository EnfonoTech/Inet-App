"""Project Invoice Controller (PIC) endpoints.

The PIC owns the invoicing lifecycle after the IM marks a POID as
"Confirmation Done". Each PO Dispatch carries a single ``pic_status`` (MS1)
plus an optional ``pic_status_ms2`` and the milestone amounts that flow into
the Cash Flow Summary dashboard.
"""

from inet_app.roles import ADMIN_NOTIFY_ROLES, PM_LEVEL_ROLES
import frappe
from frappe.utils import cint, flt, getdate, nowdate
from inet_app.api.notifications import _make_notification, _notify_role
from frappe.model.meta import get_field_precision
from inet_app.api.subcontractor_sync import (
    ALLOC_JOIN_SQL,
    ALLOC_SHARE_SQL,
    LAST_VISIT_SUBCONTRACTOR_SQL,
    paid_out_sql,
    payout_reduction_sql,
)
from inet_app.setup import ACCOUNTING_DUID_FIELDNAME

from inet_app.api.event_dates import (
    customer_invoice_events_sql,
    invoiced_in_months_clause,
    invoiced_month_options_sql,
    invoiced_amount_in_period_sql,
    customer_invoiced_date,
    invoiced_in_period_clause,
    milestone_invoiced_in_period_clause,
)
from inet_app.api.command_center import (
    _MS1_INVOICED_SQL,
    _MS1_NOT_INVOICED_SQL,
    _MS2_INVOICED_SQL,
    _MS2_NOT_INVOICED_SQL,
    _NOT_CANCELLED_SQL,
    _REPORTING_SCOPE_SQL,
    _batch_item_activity_types,
    _dashboard_etag,
    billable_amount_sql,
    _ensure_list,
    _iso_now,
    _po_dispatch_col_expr,
    _portal_filters_dict,
    _portal_row_limit,
    _sql_in_or_eq,
    _sql_like_pattern,
    excel_filter_clause,
    excel_options_from_query,
    _sql_like_tokens,
    _sql_limit_suffix,
    _sql_search_clause,
)


# Initial-state rule: if the IM has marked Work Done.submission_status =
# "Confirmation Done" (or the subcon-equivalent on PO Dispatch), the line
# enters the PIC pipeline as "Under Process to Apply"; everything else is
# "Work Not Done". This is computed on read so historical data lights up
# without a backfill — the moment the PIC actually saves a status, the
# stored value takes over.
_PIC_INITIAL_RULE_SQL = """
CASE
  WHEN IFNULL(pd.pic_status,'') != '' THEN pd.pic_status
  WHEN IFNULL(wd_sub.confirmed,0) = 1
       OR IFNULL(pd.subcon_submission_status,'') = 'Confirmation Done'
    THEN 'Under Process to Apply'
  ELSE 'Work Not Done'
END
"""


# A "PO Line Canceled" row auto-carries dispatch_status='Cancelled' (see
# update_pic_row / bulk_update_pic_status), but PIC's own views must keep
# showing it. Any default "hide dispatch_status='Cancelled'" guard in this
# module should OR against this so those rows aren't hidden from the very
# dashboards that report them.
_PIC_LINE_CANCELED_SQL = (
    "(IFNULL(pd.pic_status,'') = 'PO Line Canceled' OR IFNULL(pd.pic_status_ms2,'') = 'PO Line Canceled')"
)


# MS2's "effective" status — MS2 has no Work-Done-confirmation fallback rule
# (that only drives MS1's initial state), so blank simply reads as
# 'Work Not Done', same convention already used ad hoc elsewhere in this file.
_PIC_MS2_EFFECTIVE_SQL = "COALESCE(NULLIF(pd.pic_status_ms2,''), 'Work Not Done')"

_PIC_PENDING_STATUSES_SQL = "('Work Not Done')"

# A row is "Pending" (hasn't reached PIC yet) only when BOTH milestones are
# still genuinely untouched — a row with one milestone progressed (including
# just flagged "PO Need to Cancel") belongs in the Active stage even if the
# other hasn't started. "PO Need to Cancel" deliberately does NOT count as
# "still pending" here — flagging a line to cancel is itself PIC taking
# action on it, so it belongs on the Active page like any other in-progress
# status, not lumped in with untouched "Work Not Done" rows.
_PIC_PENDING_SQL = f"""
(({_PIC_INITIAL_RULE_SQL.strip()}) IN {_PIC_PENDING_STATUSES_SQL}
 AND {_PIC_MS2_EFFECTIVE_SQL} IN {_PIC_PENDING_STATUSES_SQL})
"""

_PIC_DISPATCH_CANCELLED_SQL = "IFNULL(pd.dispatch_status,'') = 'Cancelled'"

# Page-routing only: a dispatch-level cancellation — whether it came from
# PIC's own "PO Line Canceled" or from an unrelated desk-level cancel of the
# whole PO Dispatch — means the row is dead and belongs on the Cancelled
# page even if PIC's own pic_status hasn't caught up yet. Kept separate from
# _PIC_LINE_CANCELED_SQL, which other queries (dashboard/summary/report) use
# purely as a pic_status-driven exemption — broadening that one would
# silently change unrelated financial totals those queries were tuned for.
_PIC_EFFECTIVELY_CANCELLED_SQL = f"({_PIC_LINE_CANCELED_SQL} OR {_PIC_DISPATCH_CANCELLED_SQL})"

# Page-routing only, same spirit as _PIC_EFFECTIVELY_CANCELLED_SQL above:
# dispatch_status='Closed' is already the authoritative "both milestones
# resolved" signal update_pic_row/bulk_update_pic_status compute and persist
# (see _PIC_MS_RESOLVED_FOR_CLOSE below) — reuse it directly rather than
# re-deriving the same rule here a second time.
_PIC_DISPATCH_CLOSED_SQL = "IFNULL(pd.dispatch_status,'') = 'Closed'"
_PIC_EFFECTIVELY_CLOSED_SQL = f"({_PIC_DISPATCH_CLOSED_SQL} AND NOT {_PIC_EFFECTIVELY_CANCELLED_SQL})"

_PIC_STAGE_SQL = {
    "pending": f"({_PIC_PENDING_SQL} AND NOT {_PIC_EFFECTIVELY_CANCELLED_SQL})",
    "active": f"(NOT {_PIC_PENDING_SQL} AND NOT {_PIC_EFFECTIVELY_CANCELLED_SQL} AND NOT {_PIC_EFFECTIVELY_CLOSED_SQL})",
    "closed": _PIC_EFFECTIVELY_CLOSED_SQL,
    "cancelled": _PIC_EFFECTIVELY_CANCELLED_SQL,
}


_PIC_FROM_JOIN = f"""
FROM `tabPO Dispatch` pd
LEFT JOIN `tabIM Master` imm ON imm.name = pd.im
LEFT JOIN `tabProject Control Center` proj ON proj.name = pd.project_code
LEFT JOIN ({LAST_VISIT_SUBCONTRACTOR_SQL}) plan ON plan.po_dispatch = pd.name
LEFT JOIN (
    SELECT rp.po_dispatch AS po_dispatch,
           MAX(IF(wd.submission_status = 'Confirmation Done', 1, 0)) AS confirmed,
           CASE MAX(CASE wd.submission_status
               WHEN 'PIC Rejected'          THEN 3
               WHEN 'Confirmation Done'      THEN 2
               WHEN 'Ready for Confirmation' THEN 1
               ELSE 0 END)
               WHEN 3 THEN 'PIC Rejected'
               WHEN 2 THEN 'Confirmation Done'
               WHEN 1 THEN 'Ready for Confirmation'
               ELSE NULL
           END AS im_submission_status
    FROM `tabRollout Plan` rp
    INNER JOIN `tabDaily Execution` de ON de.rollout_plan = rp.name
    INNER JOIN `tabWork Done` wd ON wd.execution = de.name
    GROUP BY rp.po_dispatch
) wd_sub ON wd_sub.po_dispatch = pd.name
LEFT JOIN `tabINET Team` sc_team_full ON sc_team_full.name = pd.backend_team
LEFT JOIN `tabSubcontract Master` sm
       ON sm.name = COALESCE(plan.subcontractor, sc_team_full.subcontractor)
LEFT JOIN `tabSubcontract Master` sm_pd ON sm_pd.name = pd.contract
"""


# Lean FROM clause for callers that don't need team_type / subcontractor —
# notably PIC Tracker. Drops the heaviest aggregate (Rollout Plan +
# Daily Execution + INET Team grouped by po_dispatch) and the Subcontractor
# Master join. Keeps only what the initial-state rule actually reads
# (``wd_sub.confirmed``) plus the IM Master / Project Control Center joins
# used in label projection and search. ~50–80% wall-time drop on PIC
# Tracker list calls.
# plan_contract: lightweight subquery (no Daily Execution) to resolve the
# subcontractor (and its contract_model) via the Rollout Plan team.
_PIC_FROM_JOIN_LEAN = f"""
FROM `tabPO Dispatch` pd
LEFT JOIN `tabIM Master` imm ON imm.name = pd.im
LEFT JOIN `tabProject Control Center` proj ON proj.name = pd.project_code
LEFT JOIN (
    SELECT rp.po_dispatch AS po_dispatch,
           MAX(IF(wd.submission_status = 'Confirmation Done', 1, 0)) AS confirmed,
           CASE MAX(CASE wd.submission_status
               WHEN 'PIC Rejected'          THEN 3
               WHEN 'Confirmation Done'      THEN 2
               WHEN 'Ready for Confirmation' THEN 1
               ELSE 0 END)
               WHEN 3 THEN 'PIC Rejected'
               WHEN 2 THEN 'Confirmation Done'
               WHEN 1 THEN 'Ready for Confirmation'
               ELSE NULL
           END AS im_submission_status
    FROM `tabRollout Plan` rp
    INNER JOIN `tabDaily Execution` de ON de.rollout_plan = rp.name
    INNER JOIN `tabWork Done` wd ON wd.execution = de.name
    GROUP BY rp.po_dispatch
) wd_sub ON wd_sub.po_dispatch = pd.name
LEFT JOIN ({LAST_VISIT_SUBCONTRACTOR_SQL}) plan_contract ON plan_contract.po_dispatch = pd.name
LEFT JOIN `tabINET Team` sc_team ON sc_team.name = pd.backend_team
LEFT JOIN `tabSubcontract Master` sm_sub
       ON sm_sub.name = COALESCE(plan_contract.subcontractor, sc_team.subcontractor)
LEFT JOIN `tabSubcontract Master` sm_pd ON sm_pd.name = pd.contract
"""


def _pic_role_or_throw():
    roles = set(frappe.get_roles(frappe.session.user))
    required = PM_LEVEL_ROLES | {"INET PIC"}
    if not roles & required:
        user_roles = ", ".join(sorted(roles - {"All", "Guest"})) or "none"
        frappe.throw(
            f"Not permitted. Your roles: {user_roles}. "
            f"Required (any one of): {', '.join(sorted(required))}.",
            frappe.PermissionError,
        )


@frappe.whitelist()
def list_pic_rows(filters=None, limit=500, portal_filters=None, with_team_type=0, stage=None, _options=None, _summary=None):
    """Return PO Dispatch rows enriched with PIC fields + initial-state rule.

    ``filters`` (legacy): currently unused; reserved for symmetry with the
    other list_* helpers.
    ``stage``: one of "pending" / "active" / "cancelled" — the 3-way,
    mutually-exclusive-and-collectively-exhaustive partition backing the 3
    PIC pages (Pending / PIC Tracker / Cancelled). Required. See
    ``_PIC_STAGE_SQL``.
    ``portal_filters`` (JSON dict): ``search``, ``project_code``, ``site_code``,
    ``im``, ``pic_status`` (multi), ``pic_status_ms2`` (multi),
    ``dispatch_status`` (multi), ``im_status`` (multi, "__NONE__" for blank),
    ``from_date`` / ``to_date`` (against ``ms1_applied_date``). These narrow
    further *within* ``stage`` — they no longer determine the default set.
    ``with_team_type``: when truthy, include the heavy Rollout Plan
    aggregate that resolves ``team_type`` / ``subcontractor`` /
    ``subcontractor_payout_pct`` / ``subcontractor_margin_pct``. Default
    is **off** — the PIC Tracker doesn't use these columns and the
    aggregate is the dominant cost of the query.
    """
    _pic_role_or_throw()
    if stage not in _PIC_STAGE_SQL:
        frappe.throw(f"stage must be one of {sorted(_PIC_STAGE_SQL)}, got {stage!r}")
    pf = _portal_filters_dict(portal_filters)
    limit_page_length = _portal_row_limit(limit, 500)
    with_team_type = bool(cint(with_team_type))

    where = [
        "1=1",
        "IFNULL(pd.is_internal_work, 0) = 0",
        "IFNULL(pd.is_dummy_po, 0) = 0",
        _PIC_STAGE_SQL[stage],
    ]
    params = []

    for col, key in (
        ("pd.project_code", "project_code"),
        ("pd.site_code", "site_code"),
        ("pd.im", "im"),
    ):
        c, p = _sql_in_or_eq(col, pf.get(key))
        if c:
            where.append(c)
            params.extend(p)

    pic_vals = _ensure_list(pf.get("pic_status"))
    pic_ms2_vals = _ensure_list(pf.get("pic_status_ms2"))

    if pic_vals and pic_ms2_vals:
        # Both filters set → OR logic, so a line is shown if either its MS1
        # effective status or its MS2 status matches.
        ph1 = ", ".join(["%s"] * len(pic_vals))
        ph2 = ", ".join(["%s"] * len(pic_ms2_vals))
        where.append(
            f"(({_PIC_INITIAL_RULE_SQL.strip()}) IN ({ph1})"
            f" OR IFNULL(pd.pic_status_ms2,'') IN ({ph2}))"
        )
        params.extend(pic_vals)
        params.extend(pic_ms2_vals)
    elif pic_vals:
        ph = ", ".join(["%s"] * len(pic_vals))
        where.append(f"({_PIC_INITIAL_RULE_SQL.strip()}) IN ({ph})")
        params.extend(pic_vals)
    elif pic_ms2_vals:
        ph = ", ".join(["%s"] * len(pic_ms2_vals))
        where.append(f"IFNULL(pd.pic_status_ms2,'') IN ({ph})")
        params.extend(pic_ms2_vals)

    # Dated by the CUSTOMER INVOICE, through the one definition the whole app
    # shares. This used to filter on pd.ms1_applied_date — a Master Tracker
    # column that nothing has written since 2026-09-10, so every figure here
    # read 0.00 for any recent period while the Monthly Roll-up beside it,
    # which groups by invoice month, showed the real money.
    _inv_c, _inv_p = invoiced_in_period_clause(pf.get("from_date"), pf.get("to_date"))
    if _inv_c:
        where.append(_inv_c)
        params.extend(_inv_p)
    _inv_dt1 = customer_invoiced_date(1)
    _inv_dt2 = customer_invoiced_date(2)

    invoice_month_vals = _ensure_list(pf.get("invoice_month"))
    if invoice_month_vals:
        # Read off the invoice, like the date range beside it — picking
        # "2026-10" and picking 1–31 Oct now select the same lines.
        _m_c, _m_p = invoiced_in_months_clause(invoice_month_vals)
        if _m_c:
            where.append(_m_c)
            params.extend(_m_p)

    # dispatch_status is purely an optional explicit narrowing filter here —
    # the `stage` clause above (driven only by pic_status/pic_status_ms2) is
    # what determines default visibility, deliberately not dispatch_status
    # (which can be hand-set from the desk for reasons unrelated to the PIC
    # flow; gating default visibility on it could let a row fall through all
    # 3 pages).
    if pf.get("dispatch_status"):
        ds_vals = _ensure_list(pf.get("dispatch_status"))
        ph = ", ".join(["%s"] * len(ds_vals))
        where.append(f"IFNULL(pd.dispatch_status,'') IN ({ph})")
        params.extend(ds_vals)

    # im_status: the IM-side submission state (Ready for Confirmation /
    # Confirmation Done / PIC Rejected) computed in wd_sub above — distinct
    # from pic_status/dispatch_status, which are PIC's own fields.
    # "__NONE__" is the sentinel this app already uses elsewhere for "blank" —
    # here that means no Work Done has ever been submitted for this line yet.
    im_status_vals = _ensure_list(pf.get("im_status"))
    if im_status_vals:
        wants_none = "__NONE__" in im_status_vals
        real_vals = [v for v in im_status_vals if v != "__NONE__"]
        parts = []
        if wants_none:
            parts.append("IFNULL(wd_sub.im_submission_status,'') = ''")
        if real_vals:
            ph = ", ".join(["%s"] * len(real_vals))
            parts.append(f"wd_sub.im_submission_status IN ({ph})")
            params.extend(real_vals)
        if parts:
            where.append("(" + " OR ".join(parts) + ")")

    isdp_vals = _ensure_list(pf.get("isdp_owner"))
    if isdp_vals:
        ph = ", ".join(["%s"] * len(isdp_vals))
        where.append(f"IFNULL(pd.isdp_owner,'') IN ({ph})")
        params.extend(isdp_vals)

    ibuy_vals = _ensure_list(pf.get("ibuy_owner"))
    if ibuy_vals:
        ph = ", ".join(["%s"] * len(ibuy_vals))
        where.append(f"IFNULL(pd.ibuy_owner,'') IN ({ph})")
        params.extend(ibuy_vals)

    # subcontractor filter — resolved after with_team_type is known so the
    # correct join alias is used (sm vs sm_sub for the Rollout Plan branch).
    subcon_vals = _ensure_list(pf.get("subcontractor"))

    # Same subcontractor/contract-model resolution `team_cols` uses below —
    # computed here too so the per-column filter and general search can
    # reference it.
    if with_team_type:
        _subcon_expr_pic = "COALESCE(sm_pd.subcontractor_name, sm.subcontractor_name)"
        _contract_model_expr_pic = "COALESCE(sm_pd.contract_model, sm.contract_model)"
    else:
        _subcon_expr_pic = "COALESCE(sm_pd.subcontractor_name, sm_sub.subcontractor_name)"
        _contract_model_expr_pic = "COALESCE(sm_pd.contract_model, sm_sub.contract_model)"

    sqc_expr = _po_dispatch_col_expr("sqc_status")
    pat_expr = _po_dispatch_col_expr("pat_status")
    im_rej_expr = _po_dispatch_col_expr("im_rejection_remark")
    pic_rej_expr = _po_dispatch_col_expr("pic_rejection_remark")
    _pic_rej_bare = pic_rej_expr.split(" AS ")[0]

    # Per-column "Manage Table" filters — see list_im_rollout_plans (in
    # command_center.py) for the rationale (each column matched independently
    # and ANDed, not blended into the wide `search` clause below; same
    # expressions widen that search too, so both paths cover the same fields).
    col_filter_map = {
        "subcontract": _subcon_expr_pic,
        "contract_model": _contract_model_expr_pic,
        "poid": "COALESCE(NULLIF(pd.poid,''), pd.name)",
        "po_no": "IFNULL(pd.po_no,'')",
        "po_status": "IFNULL(pd.dispatch_status,'')",
        "project_domain": "COALESCE(NULLIF(pd.project_domain,''), proj.project_domain, '')",
        "project": "IFNULL(pd.project_code,'')",
        "item": "IFNULL(pd.item_code,'')",
        "description": "IFNULL(pd.item_description,'')",
        "duid": "IFNULL(pd.site_code,'')",
        "qty": "CAST(pd.qty AS CHAR)",
        "confirmed_qty": "CAST(pd.confirmed_qty AS CHAR)",
        "unit_price": "CAST(pd.rate AS CHAR)",
        "line_amount": "CAST(pd.line_amount AS CHAR)",
        "confirmed_amount": "CAST(pd.confirmed_amount AS CHAR)",
        "tax_rate": "IFNULL(pd.tax_rate,'')",
        "payment_terms": "IFNULL(pd.payment_terms,'')",
        "im_status": "IFNULL(wd_sub.im_submission_status,'')",
        # PicStatusBadge renders "Work Not Done" for an empty value — mirror
        # that so the dropdown offers the label the column actually shows.
        "pic_status_ms1": f"IF(({_PIC_INITIAL_RULE_SQL.strip()}) = '', 'Work Not Done', ({_PIC_INITIAL_RULE_SQL.strip()}))",
        "pic_rejection_reason": _pic_rej_bare,
        "customer": "IFNULL(proj.customer,'')",
        # Linked Invoice is fetched by _batch_linked_invoices() after the main
        # query, so it has no column here. Mirror that lookup as a correlated
        # subquery — same Sales Invoice Item -> Sales Invoice hop and the same
        # "SI-0001|Submitted" formatting the column renders.
        "linked_invoice": (
            "IFNULL((SELECT GROUP_CONCAT(DISTINCT CONCAT(si_l.name, '|', "
            "CASE WHEN si_l.docstatus = 1 THEN 'Submitted' "
            "WHEN si_l.docstatus = 0 THEN 'Draft' ELSE '?' END) "
            "ORDER BY si_l.name SEPARATOR ', ') "
            "FROM `tabSales Invoice Item` sii_l "
            "JOIN `tabSales Invoice` si_l ON si_l.name = sii_l.parent AND si_l.docstatus < 2 "
            "WHERE sii_l.poid = pd.name), '')"
        ),
        # Column shows the IM's full name, falling back to the raw code.
        "im": "IFNULL(NULLIF(imm.full_name,''), IFNULL(pd.im,''))",
        "invoicing_month_ms1": "IFNULL(pd.ms1_invoice_month,'')",
        "invoicing_month_ms2": "IFNULL(pd.ms2_invoice_month,'')",
        "isdp_owner": "IFNULL(pd.isdp_owner,'')",
        "ibuy_owner": "IFNULL(pd.ibuy_owner,'')",
        "applied_date_ms1": "CAST(pd.ms1_applied_date AS CHAR)",
        "ms1": "CAST(pd.ms1_pct AS CHAR)",
        "ms1_amt": "CAST(pd.ms1_amount AS CHAR)",
        "ms1_invoiced": "CAST(pd.ms1_invoiced AS CHAR)",
        "ms1_unbilled": "CAST(pd.ms1_unbilled AS CHAR)",
        # A line whose PO never had a second milestone (ms2_pct = 0 —
        # 87.5% of them) renders "NIL", not "Work Not Done". Mirror of
        # picMs2Label in frontend/src/pages/pic/picShared.jsx.
        "pic_status_ms2": (
            "IF(IFNULL(pd.ms2_pct,0) <= 0, 'NIL', IF(IFNULL(pd.pic_status_ms2,'') = '', 'Work Not Done', pd.pic_status_ms2))"
        ),
        "applied_date_ms2": "CAST(pd.ms2_applied_date AS CHAR)",
        "ms2": "CAST(pd.ms2_pct AS CHAR)",
        "ms2_amt": "CAST(pd.ms2_amount AS CHAR)",
        "ms2_invoiced": "CAST(pd.ms2_invoiced AS CHAR)",
    }
    # Not backend-filterable: "Edit" is an action column.
    column_filters_pic = pf.get("column_filters")
    if isinstance(column_filters_pic, str):
        try:
            column_filters_pic = frappe.parse_json(column_filters_pic)
        except Exception:
            column_filters_pic = None
    if isinstance(column_filters_pic, dict):
        for col_key, raw_val in column_filters_pic.items():
            # Excel-style value filter — must be handled before
            # _sql_like_pattern(), which cannot take a dict.
            if isinstance(raw_val, dict):
                _c, _p = excel_filter_clause(col_filter_map.get(col_key), raw_val)
                if _c:
                    where.append(_c)
                    params.extend(_p)
                continue
            pat = _sql_like_pattern(raw_val)
            if not pat:
                continue
            expr = col_filter_map.get(col_key)
            if not expr:
                continue
            where.append(f"{expr} LIKE %s")
            params.append(pat)

    search = pf.get("search") or pf.get("q") or ""
    if search:
        concat_parts_pic = [
            "IFNULL(pd.poid,''), IFNULL(pd.po_no,''), IFNULL(pd.item_code,''),",
            "IFNULL(pd.item_description,''),",
            "IFNULL(pd.project_code,''), IFNULL(proj.project_name,''),",
            "COALESCE(NULLIF(pd.project_domain,''), proj.project_domain, ''),",
            "IFNULL(pd.site_code,''), IFNULL(pd.site_name,''),",
            "IFNULL(pd.center_area,''), IFNULL(imm.full_name,''),",
            "IFNULL(pd.isdp_owner,''), IFNULL(pd.ibuy_owner,''),",
            "IFNULL(pd.payment_terms,''),",
            f"IFNULL({_subcon_expr_pic},''), IFNULL({_contract_model_expr_pic},''),",
            f"IFNULL({_pic_rej_bare},'')",
        ]
        clause, like_params = _sql_search_clause(
            "CONCAT_WS(' '," + " ".join(concat_parts_pic) + ")",
            search,
            exact_cols=["IFNULL(pd.poid,'')", "IFNULL(pd.site_code,'')"],
        )
        if clause:
            where.append(clause)
            params.extend(like_params)

    if with_team_type:
        team_cols = (
            "plan.team_type AS team_type, "
            "COALESCE(sm_pd.subcontractor_name, sm.subcontractor_name) AS subcontractor, "
            "COALESCE(sm_pd.sub_payout_pct, sm.sub_payout_pct) AS subcontractor_payout_pct, "
            "COALESCE(sm_pd.inet_margin_pct, sm.inet_margin_pct) AS subcontractor_margin_pct, "
            "COALESCE(sm_pd.contract_model, sm.contract_model) AS contract_model"
        )
        from_clause = _PIC_FROM_JOIN
    else:
        team_cols = (
            "NULL AS team_type, "
            "COALESCE(sm_pd.subcontractor_name, sm_sub.subcontractor_name) AS subcontractor, "
            "NULL AS subcontractor_payout_pct, "
            "NULL AS subcontractor_margin_pct, "
            "COALESCE(sm_pd.contract_model, sm_sub.contract_model) AS contract_model"
        )
        from_clause = _PIC_FROM_JOIN_LEAN

    # Toolbar dropdowns: Subcontract, Contract Model, Domain — each on what its
    # cell renders, and each accepting FILTER_BLANK.
    sc_col = "COALESCE(sm_pd.name, sm.name)" if with_team_type else "COALESCE(sm_pd.name, sm_sub.name)"
    for _expr, _vals in ((sc_col, subcon_vals),
                         (_contract_model_expr_pic, pf.get("contract_model")),
                         (col_filter_map["project_domain"], pf.get("domain"))):
        clause, p = _sql_in_or_eq(_expr, _vals)
        if clause:
            where.append(clause)
            params.extend(p)

    vat_frac = _TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")
    sql = f"""
    SELECT  /* {limit_page_length} = 0 → unlimited; with_team_type={int(with_team_type)} */
      pd.name AS po_dispatch,
      pd.poid,
      pd.po_no,
      pd.po_line_no,
      pd.customer,
      pd.item_code,
      pd.item_description,
      pd.qty,
      pd.confirmed_qty,
      pd.confirmed_amount,
      pd.remaining_qty,
      pd.remaining_qty_action,
      pd.confirmation_date,
      pd.rate,
      pd.line_amount,
      pd.tax_rate,
      COALESCE(NULLIF(pd.project_domain,''), proj.project_domain, '') AS project_domain,
      pd.project_code,
      proj.project_name AS project_name,
      pd.site_code,
      pd.site_name,
      pd.center_area,
      pd.im,
      imm.full_name AS im_full_name,
      pd.dispatch_status,
      pd.payment_terms,
      {sqc_expr}, {pat_expr}, {im_rej_expr}, {pic_rej_expr},
      ({_PIC_INITIAL_RULE_SQL.strip()}) AS pic_status_effective,
      pd.pic_status AS pic_status_stored,
      pd.pic_status_ms2,
      pd.isdp_owner, pd.ibuy_owner,
      pd.pic_detail_remark, pd.pic_detail_remark_ms2,
      pd.im_confirmation_note,
      pd.ms1_pct, pd.ms2_pct,
      pd.ms1_amount, pd.ms2_amount,
      pd.ms1_invoiced, pd.ms2_invoiced,
      pd.ms1_unbilled, pd.ms2_unbilled,
      ROUND(IFNULL(pd.ms1_invoiced, 0) * ({vat_frac}), 2) AS ms1_vat,
      ROUND(IFNULL(pd.ms2_invoiced, 0) * ({vat_frac}), 2) AS ms2_vat,
      pd.ms1_applied_date, pd.ms2_applied_date,
      -- The date the app means by "invoiced": the Sales Invoice's own
      -- posting date, the imported month for milestones billed before the
      -- portal raised invoices. The same definition every filter and report
      -- uses, so the column agrees with the figures above it.
      {_inv_dt1} AS ms1_invoiced_date,
      {_inv_dt2} AS ms2_invoiced_date,
      pd.ms1_invoice_month, pd.ms2_invoice_month,
      pd.ms1_ibuy_inv_date, pd.ms2_ibuy_inv_date,
      pd.ms1_payment_received_date, pd.ms2_payment_received_date,
      pd.remaining_milestone_pct,
      {team_cols},
      pd.modified,
      wd_sub.im_submission_status
    {from_clause}
    WHERE {' AND '.join(where)}
    ORDER BY pd.modified DESC
    {_sql_limit_suffix(limit_page_length)}
    """
    if _options:
        _e = col_filter_map.get(_options.get("col_key"))
        if not _e:
            return {"values": [], "has_blanks": False, "total": 0, "supported": False}
        return excel_options_from_query(
            from_clause.strip().replace("FROM ", "", 1), " AND ".join(where), params, _e,
            bucket=_options.get("bucket"), search=_options.get("search"),
            limit=_options.get("limit"), label_kind=_options.get("label_kind"),
        )
    if _summary:
        # The PIC's page IS the invoicing roll-up, so unlike the PM pages the
        # money breakdown is the point. Unbilled is the actionable figure —
        # value sitting in a milestone nobody has invoiced yet.
        from inet_app.api.command_center import summary_from_query
        _st = "IFNULL(pd.pic_status,'')"
        return summary_from_query(
            from_clause.strip().replace("FROM ", "", 1), " AND ".join(where), params, [
                {"key": "lines", "label": "Lines", "agg": "count"},
                {"key": "duids", "label": "DUIDs", "agg": "count_distinct",
                 "expr": "NULLIF(IFNULL(pd.site_code,''), '')"},
                {"key": "value", "label": "Value", "agg": "sum",
                 "expr": billable_amount_sql("pd"), "format": "money"},
                {"key": "ms1_unbilled", "label": "MS1", "agg": "sum", "group": "Unbilled",
                 "expr": "IFNULL(pd.ms1_unbilled, 0)", "format": "money", "tone": "warn",
                 "hint": "MS1 value not yet invoiced"},
                {"key": "ms2_unbilled", "label": "MS2", "agg": "sum", "group": "Unbilled",
                 "expr": "IFNULL(pd.ms2_unbilled, 0)", "format": "money", "tone": "warn",
                 "hint": "MS2 value not yet invoiced"},
                {"key": "invoiced", "label": "Invoiced", "agg": "sum", "group": "Billed",
                 "expr": "IFNULL(pd.ms1_invoiced, 0) + IFNULL(pd.ms2_invoiced, 0)",
                 "format": "money", "tone": "good"},
                {"key": "ready", "label": "Ready", "agg": "count_if", "group": "Stage",
                 "cond": f"{_st} = 'Ready for Invoice'", "tone": "info", "hide_if_zero": True},
                {"key": "submitted", "label": "Submitted", "agg": "count_if", "group": "Stage",
                 "cond": f"{_st} = 'Commercial Invoice Submitted'", "tone": "info", "hide_if_zero": True},
                {"key": "closed", "label": "Closed", "agg": "count_if", "group": "Stage",
                 "cond": f"{_st} = 'Commercial Invoice Closed'", "tone": "good", "hide_if_zero": True},
                {"key": "rejected", "label": "Rejected", "agg": "count_if", "group": "Stage",
                 "cond": f"{_st} IN ('I-BUY Rejected','ISDP Rejected')", "tone": "bad",
                 "hide_if_zero": True},
                {"key": "work_not_done", "label": "Work not done", "agg": "count_if",
                 "cond": f"{_st} = 'Work Not Done'", "tone": "warn", "hide_if_zero": True},
            ])

    # Total matching count + MS1/MS2 sums, independent of the row-limit cap
    # above — the FE "Total Lines" indicator and KPI strip must reflect
    # every row matching the filters, not just however many were fetched
    # into the table (a rowLimit=20 view must not show a 20-row sum as if
    # it were the whole filtered set).
    agg = (frappe.db.sql(
        f"""
        SELECT COUNT(*) AS total,
               COALESCE(SUM(pd.ms1_amount), 0) AS ms1_amount_total,
               COALESCE(SUM(pd.ms1_invoiced), 0) AS ms1_invoiced_total,
               COALESCE(SUM(ROUND(IFNULL(pd.ms1_invoiced, 0) * ({vat_frac}), 2)), 0) AS ms1_vat_total,
               COALESCE(SUM(pd.ms2_amount), 0) AS ms2_amount_total,
               COALESCE(SUM(pd.ms2_invoiced), 0) AS ms2_invoiced_total,
               COALESCE(SUM(ROUND(IFNULL(pd.ms2_invoiced, 0) * ({vat_frac}), 2)), 0) AS ms2_vat_total
        {from_clause}
        WHERE {' AND '.join(where)}
        """,
        tuple(params),
        as_dict=True,
    ) or [{}])[0]
    total_count = cint(agg.get("total") or 0)

    rows = frappe.db.sql(sql, tuple(params), as_dict=True)
    if rows:
        act_map = _batch_item_activity_types(rows)
        inv_map = _batch_linked_invoices([r["po_dispatch"] for r in rows])
        for r in rows:
            r["activity_type"] = act_map.get(r.get("item_code") or "")
            r["linked_invoices_csv"] = inv_map.get(r["po_dispatch"])
        # The per-subcontractor split, so the Subcontract column can show the
        # "+1" marker and the detail popup the full breakdown. A line with one
        # supplier gets a one-entry list and renders exactly as before; a line
        # with none gets no list at all. One batched query for the page.
        from inet_app.api.subcontractor_sync import attach_allocations
        attach_allocations(rows, key="po_dispatch")
    return {
        "rows": rows,
        "total_count": total_count,
        "totals": {
            "ms1_amount": flt(agg.get("ms1_amount_total") or 0),
            "ms1_invoiced": flt(agg.get("ms1_invoiced_total") or 0),
            "ms1_vat": flt(agg.get("ms1_vat_total") or 0),
            "ms2_amount": flt(agg.get("ms2_amount_total") or 0),
            "ms2_invoiced": flt(agg.get("ms2_invoiced_total") or 0),
            "ms2_vat": flt(agg.get("ms2_vat_total") or 0),
        },
    }


def _batch_linked_invoices(po_dispatch_names):
    """Return {po_dispatch: "SI-0001|Submitted, SI-0002|Draft"} for every name
    in ``po_dispatch_names`` that has at least one linked Sales Invoice Item.

    A separate batched query (not a JOIN folded into the caller's main
    SELECT) so it can't multiply rows in callers — like ``list_pic_rows`` —
    that already carry other one-to-many joins.
    """
    names = list({n for n in (po_dispatch_names or []) if n})
    if not names or not frappe.db.has_column("Sales Invoice Item", "poid"):
        return {}
    ph = ", ".join(["%s"] * len(names))
    rows = frappe.db.sql(
        f"""
        SELECT sii.poid AS po_dispatch,
               GROUP_CONCAT(DISTINCT CONCAT(si.name, '|',
                 CASE WHEN si.docstatus = 1 THEN 'Submitted'
                      WHEN si.docstatus = 0 THEN 'Draft' ELSE '?' END)
                 ORDER BY si.name SEPARATOR ', ') AS linked_invoices_csv
        FROM `tabSales Invoice Item` sii
        JOIN `tabSales Invoice` si ON si.name = sii.parent AND si.docstatus < 2
        WHERE sii.poid IN ({ph})
        GROUP BY sii.poid
        """,
        tuple(names),
        as_dict=True,
    )
    return {r["po_dispatch"]: r["linked_invoices_csv"] for r in rows}


def _batch_draft_invoices_by_milestone(poids):
    """Return {(poid, "MS1"|"MS2"): sales_invoice_name} for every DRAFT
    (docstatus=0) Sales Invoice Item among ``poids`` — used by
    create_sales_invoice_from_pic to block spinning up a duplicate draft for
    a POID/milestone that already has one sitting unsubmitted.

    A legacy line with no ``milestone`` tag can't be attributed to one
    milestone or the other, so it conservatively blocks BOTH — safer than
    guessing and letting a real duplicate through.
    """
    names = list({n for n in (poids or []) if n})
    if not names or not frappe.db.has_column("Sales Invoice Item", "poid"):
        return {}
    ph = ", ".join(["%s"] * len(names))
    # Selecting milestone only when the column is really there. Guarding on
    # `poid` alone was not enough: `poid` arrives on every financial document
    # from the POID Accounting Dimension, while `milestone` is an inet_app
    # custom field the sales side only started creating later (see
    # setup._ensure_pic_sales_invoice_fields), so a site can have the first
    # and not the second — the guard passed there and the query then died on
    # "Unknown column 'sii.milestone' in 'SELECT'", which is a 500 out of
    # create_sales_invoice_from_pic. Without the column every draft reads as
    # untagged, which the loop below already treats as blocking BOTH
    # milestones — so duplicate protection stays on rather than switching
    # itself off, which returning {} here would have done.
    ms_expr = (
        "UPPER(IFNULL(sii.milestone,''))"
        if frappe.db.has_column("Sales Invoice Item", "milestone")
        else "''"
    )
    rows = frappe.db.sql(
        f"""
        SELECT sii.poid AS poid, {ms_expr} AS milestone, si.name AS si_name
        FROM `tabSales Invoice Item` sii
        JOIN `tabSales Invoice` si ON si.name = sii.parent
        WHERE si.docstatus = 0 AND sii.poid IN ({ph})
        """,
        tuple(names),
        as_dict=True,
    )
    out = {}
    for r in rows:
        ms = r["milestone"]
        if ms in ("MS1", "MS2"):
            out.setdefault((r["poid"], ms), r["si_name"])
        else:
            out.setdefault((r["poid"], "MS1"), r["si_name"])
            out.setdefault((r["poid"], "MS2"), r["si_name"])
    return out


# PO Dispatch.tax_rate is a free-text field — almost always "15%", sometimes
# a raw fraction like "0.15", occasionally blank. Normalize to a fraction for
# VAT math; default to the standard 15% KSA rate when nothing is recorded.
_TAX_RATE_FRACTION_SQL = """
    CASE
      WHEN {col} IS NULL OR {col} = '' THEN 0.15
      WHEN LOCATE('%%', {col}) > 0 THEN CAST(REPLACE({col}, '%%', '') AS DECIMAL(10,4)) / 100
      ELSE CAST({col} AS DECIMAL(10,4))
    END
"""


def _vat_on_sql(amount_expr, tax_col="pd.tax_rate"):
    """VAT on ``amount_expr`` using the PO line's ``tax_rate`` field."""
    frac = _TAX_RATE_FRACTION_SQL.format(col=tax_col)
    return f"IFNULL({amount_expr}, 0) * ({frac})"


# Invoice Detail column filters. The report is a UNION of the MS1/MS2 blocks
# wrapped in `SELECT * FROM (...) u`, so every column is filterable on the
# outer alias — no need to push conditions into both blocks.
_INVOICE_DETAIL_COL_MAP = {
    "contract": "IFNULL(u.contract,'')",
    "sub_contract": "IFNULL(u.sub_contract,'')",
    "sub_contract_no": "IFNULL(u.subcontract_no,'')",
    "project_domain": "IFNULL(u.project_domain,'')",
    "project": "IFNULL(u.project_code,'')",
    "poid": "IFNULL(u.poid,'')",
    "duid": "IFNULL(u.duid,'')",
    "invoice_no": "IFNULL(u.invoice_no,'')",
    "invoice_date": "CAST(u.invoice_date AS CHAR)",
    "customer": "IFNULL(u.customer,'')",
    "tax_amount": "CAST(u.invoice_tax_amount AS CHAR)",
    "invoice_amt_incl_tax": "CAST(u.invoice_amount_incl_tax AS CHAR)",
    "po_type": "IFNULL(u.po_type,'')",
    "po_no": "IFNULL(u.po_no,'')",
    "item": "IFNULL(u.item_code,'')",
    "description": "IFNULL(u.item_description,'')",
    "qty": "CAST(u.qty AS CHAR)",
    "rate": "CAST(u.rate AS CHAR)",
    "invoiced_amount": "CAST(u.invoiced_amount AS CHAR)",
    "acceptance": "IFNULL(u.acceptance,'')",
    "vat_amount": "CAST(u.vat_amount AS CHAR)",
    "grand_total": "CAST(u.grand_total AS CHAR)",
    "payment_terms": "IFNULL(u.payment_terms,'')",
    # Column shows the IM's full name; the union carries the code.
    "im": ("IFNULL(NULLIF((SELECT full_name FROM `tabIM Master` WHERE name = u.im), ''), "
           "IFNULL(u.im,''))"),
}


def _invoice_detail_milestone_sql(ms, where_extra):
    """SELECT block for one milestone (1 or 2) of the Invoice Detail report.

    Row grain is (PO Dispatch, milestone) — one row per milestone that was
    actually invoiced, matching the historical "Invoices Data" Excel import
    exactly: a POID with both AC1 and AC2 legacy invoices is 2 rows there,
    so it's 2 rows here too. list_invoice_detail_rows UNIONs the MS1 and MS2
    blocks together.

    Invoice No. is the one column that has to serve both eras: a stored
    legacy_ms{n}_invoice_no (pre-system, not a real document) when present,
    else whatever real, submitted Sales Invoice(s) cover this POID/milestone
    (Sales Invoice Item.poid stores the PO Dispatch *name*, not its poid
    field — see create_sales_invoice_from_pic). PO Type is the only other
    column with no live equivalent anywhere — everything else below
    (Contract, Sub Contract, Sub Contract No., Invoice Date) resolves from
    existing, already ~100%-populated links; a legacy field was tried for
    each of those first and dropped once the live source proved better:
    Contract/Sub Contract == Subcontract Master.contract_model/
    subcontractor_name via pd.contract (99.9% filled — confirmed exact
    value match against the historical Excel, e.g. "INet Telecom F&C"),
    Sub Contract No. == PO Intake Line.sub_contract_no via po_intake/
    po_line_no (100% filled), Invoice Date == pd.ms{n}_ibuy_inv_date (the
    "IBUY / INV date" column PIC already fills in — ~99% filled for MS1),
    falling back to the real Sales Invoice's posting_date when that's blank.
    """
    n = str(ms)
    acc = "MS1" if n == "1" else "MS2"
    invoiced_col = f"pd.ms{n}_invoiced"
    legacy_no_col = f"pd.legacy_ms{n}_invoice_no"
    _inv_date_sql = customer_invoiced_date(int(n))
    vat_frac = _TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")
    vat_frac_p2 = _TAX_RATE_FRACTION_SQL.format(col="p2.tax_rate")
    # Same column-may-not-exist problem as _batch_draft_invoices_by_milestone:
    # without `milestone` on Sales Invoice Item this report 500s instead of
    # rendering. Dropping the predicate matches the POID's invoice to both
    # milestone rows rather than to neither — the number shown is still a real
    # invoice for that line, where the alternative is an empty column on every
    # system-invoiced row. Sites that have run the migrate keep the split.
    ms_match = (
        f" AND UPPER(IFNULL(sii.milestone,'')) = '{acc}'"
        if frappe.db.has_column("Sales Invoice Item", "milestone")
        else ""
    )
    where = [
        "IFNULL(pd.is_internal_work, 0) = 0",
        f"(IFNULL({invoiced_col}, 0) > 0 OR (IFNULL({legacy_no_col}, '') != ''))",
    ] + where_extra
    # project_domain/im are usually blank directly on PO Dispatch for older
    # dispatches (verified: 0% and 0.4% fill rate respectively on invoiced
    # rows) — fall back to the linked Project Control Center, same
    # resolution PIC already relies on elsewhere (see line ~2462).
    return f"""
    SELECT
      pd.name AS po_dispatch,
      '{acc}' AS acceptance,
      sm.contract_model AS contract,
      sm.subcontractor_name AS sub_contract,
      COALESCE(NULLIF(pd.project_domain, ''), pcc.project_domain) AS project_domain,
      pd.poid,
      pd.site_code AS duid,
      COALESCE(
        NULLIF({legacy_no_col}, ''),
        (SELECT GROUP_CONCAT(DISTINCT si.name ORDER BY si.name SEPARATOR ', ')
         FROM `tabSales Invoice Item` sii
         JOIN `tabSales Invoice` si ON si.name = sii.parent AND si.docstatus = 1
         WHERE sii.poid = pd.name{ms_match})
      ) AS invoice_no,
      IF(IFNULL({legacy_no_col}, '') != '', 'Legacy', 'System') AS source,
      -- The one definition the whole app shares. This report used to put the
      -- imported IBUY date FIRST and the Sales Invoice second — the reverse
      -- of every other surface — so a milestone holding both showed one date
      -- here and another everywhere else.
      {_inv_date_sql} AS invoice_date,
      pd.customer,
      pd.legacy_po_type AS po_type,
      pd.po_no,
      pd.item_code,
      pd.item_description,
      pd.qty,
      pd.confirmed_qty,
      pd.confirmed_amount,
      pd.rate,
      {invoiced_col} AS invoiced_amount,
      pd.project_code,
      pil.sub_contract_no AS subcontract_no,
      ROUND(IFNULL({invoiced_col}, 0) * ({vat_frac}), 2) AS vat_amount,
      ROUND(IFNULL({invoiced_col}, 0) * (1 + ({vat_frac})), 2) AS grand_total,
      COALESCE(NULLIF(pd.im, ''), pcc.implementation_manager) AS im,
      pd.payment_terms,
      pd.dispatch_status,
      CASE WHEN IFNULL({legacy_no_col}, '') != '' THEN
        (SELECT ROUND(SUM(IFNULL(p2.ms{n}_invoiced, 0) * ({vat_frac_p2})), 2)
         FROM `tabPO Dispatch` p2
         WHERE p2.legacy_ms{n}_invoice_no = {legacy_no_col})
      ELSE NULL END AS invoice_tax_amount,
      CASE WHEN IFNULL({legacy_no_col}, '') != '' THEN
        (SELECT ROUND(SUM(IFNULL(p2.ms{n}_invoiced, 0) * (1 + ({vat_frac_p2}))), 2)
         FROM `tabPO Dispatch` p2
         WHERE p2.legacy_ms{n}_invoice_no = {legacy_no_col})
      ELSE NULL END AS invoice_amount_incl_tax
    FROM `tabPO Dispatch` pd
    LEFT JOIN `tabProject Control Center` pcc ON pcc.name = pd.project_code
    LEFT JOIN `tabSubcontract Master` sm ON sm.name = pd.contract
    LEFT JOIN `tabPO Intake Line` pil ON pil.parent = pd.po_intake AND pil.po_line_no = pd.po_line_no
    WHERE {' AND '.join(where)}
    """


@frappe.whitelist()
def list_invoice_detail_rows(portal_filters=None, limit=500, _options=None, _summary=None):
    """Row-level Invoice Detail report — mirrors the historical "Invoices
    Data" Excel sheet 1:1 (same columns, same order, same sort). Only
    legacy_ms{1,2}_invoice_no/legacy_po_type have no live equivalent and
    need the one-time historical import; everything else resolves from
    existing links (see _invoice_detail_milestone_sql). One row per
    (PO Dispatch, milestone) actually invoiced.

    portal_filters: search, project_code, site_code, im (all multi/single),
    invoice_month (YYYY-MM, multi), acceptance ("MS1"/"MS2", multi),
    source ("Legacy"/"System", multi).
    """
    _pic_role_or_throw()
    pf = _portal_filters_dict(portal_filters)
    limit_page_length = _portal_row_limit(limit, 500)

    where_extra = []
    params_extra = []
    for col, key in (
        ("pd.project_code", "project_code"),
        ("pd.site_code", "site_code"),
        ("pd.im", "im"),
    ):
        c, p = _sql_in_or_eq(col, pf.get(key))
        if c:
            where_extra.append(c)
            params_extra.extend(p)

    search = pf.get("search") or pf.get("q") or ""
    search_clause, search_params = (None, [])
    if search:
        search_clause, search_params = _sql_search_clause(
            "CONCAT_WS(' ', IFNULL(pd.poid,''), IFNULL(pd.po_no,''), IFNULL(pd.item_code,''),"
            " IFNULL(pd.item_description,''), IFNULL(pd.project_code,''), IFNULL(pd.site_code,''),"
            " IFNULL(pd.customer,''), IFNULL(pd.legacy_ms1_invoice_no,''), IFNULL(pd.legacy_ms2_invoice_no,''))",
            search,
            exact_cols=["IFNULL(pd.poid,'')", "IFNULL(pd.site_code,'')"],
        )

    acceptance_vals = set(_ensure_list(pf.get("acceptance")))
    source_vals = _ensure_list(pf.get("source"))
    invoice_month_vals = _ensure_list(pf.get("invoice_month"))

    def _block_where(n):
        w = list(where_extra)
        p = list(params_extra)
        if search_clause:
            w.append(search_clause)
            p.extend(search_params)
        if source_vals:
            legacy_col = f"pd.legacy_ms{n}_invoice_no"
            parts = []
            if "Legacy" in source_vals:
                parts.append(f"IFNULL({legacy_col}, '') != ''")
            if "System" in source_vals:
                parts.append(f"IFNULL({legacy_col}, '') = ''")
            if parts:
                w.append("(" + " OR ".join(parts) + ")")
        if invoice_month_vals:
            ph = ", ".join(["%s"] * len(invoice_month_vals))
            w.append(f"DATE_FORMAT(pd.ms{n}_invoice_month, '%%Y-%%m') IN ({ph})")
            p.extend(invoice_month_vals)
        return w, p

    blocks = []
    all_params = []
    for n in ("1", "2"):
        acc = "MS1" if n == "1" else "MS2"
        if acceptance_vals and acc not in acceptance_vals:
            continue
        w, p = _block_where(n)
        blocks.append(_invoice_detail_milestone_sql(n, w))
        all_params.extend(p)

    if not blocks:
        return {"rows": [], "total_count": 0}

    union_sql = "\nUNION ALL\n".join(blocks)

    # Per-column filters applied on the wrapper, after the UNION.
    outer_where = ["u.invoice_no IS NOT NULL", "u.invoice_no != ''"]
    outer_params = []
    # Toolbar dropdowns, on the same columns the cells render.
    for _ck, _key in (("sub_contract", "subcontractor"), ("contract", "contract_model"),
                      ("project_domain", "domain")):
        _c, _p = _sql_in_or_eq(_INVOICE_DETAIL_COL_MAP[_ck], pf.get(_key))
        if _c:
            outer_where.append(_c)
            outer_params.extend(_p)
    _cf = pf.get("column_filters")
    if isinstance(_cf, str):
        try:
            _cf = frappe.parse_json(_cf)
        except Exception:
            _cf = None
    if isinstance(_cf, dict):
        for _ck, _cv in _cf.items():
            _expr = _INVOICE_DETAIL_COL_MAP.get(_ck)
            if not _expr:
                continue
            if isinstance(_cv, dict):
                _c, _p = excel_filter_clause(_expr, _cv)
                if _c:
                    outer_where.append(_c)
                    outer_params.extend(_p)
            else:
                _pat = _sql_like_pattern(_cv)
                if _pat:
                    outer_where.append(f"{_expr} LIKE %s")
                    outer_params.append(_pat)
    outer_sql = " AND ".join(outer_where)

    if _options:
        _e = _INVOICE_DETAIL_COL_MAP.get(_options.get("col_key"))
        if not _e:
            return {"values": [], "has_blanks": False, "total": 0, "supported": False}
        return excel_options_from_query(
            f"({union_sql}) u", outer_sql, list(all_params) + outer_params, _e,
            bucket=_options.get("bucket"), search=_options.get("search"),
            limit=_options.get("limit"), label_kind=_options.get("label_kind"),
        )
    if _summary:
        # An invoice report: how many invoices, over how many lines, and what
        # they add up to before and after VAT.
        from inet_app.api.command_center import summary_from_query
        return summary_from_query(
            f"({union_sql}) u", outer_sql, list(all_params) + outer_params, [
                {"key": "lines", "label": "Lines", "agg": "count"},
                {"key": "invoices", "label": "Invoices", "agg": "count_distinct",
                 "expr": "NULLIF(IFNULL(u.invoice_no,''), '')"},
                {"key": "duids", "label": "DUIDs", "agg": "count_distinct",
                 "expr": "NULLIF(IFNULL(u.duid,''), '')"},
                {"key": "net", "label": "Net", "agg": "sum", "group": "Amount",
                 "expr": "IFNULL(u.invoiced_amount, 0)", "format": "money"},
                {"key": "vat", "label": "VAT", "agg": "sum", "group": "Amount",
                 "expr": "IFNULL(u.vat_amount, 0)", "format": "money"},
                {"key": "gross", "label": "Total", "agg": "sum", "group": "Amount",
                 "expr": "IFNULL(u.grand_total, 0)", "format": "money", "tone": "good"},
            ])
    # A row with no resolved invoice_no (neither a legacy number nor a real
    # submitted Sales Invoice) isn't actually invoiced yet — ms{n}_invoiced
    # can be set from a PIC status change alone, with no invoice document
    # behind it — so it doesn't belong on an Invoice Detail report at all.
    # params appear twice per block due to the WHERE clause being reused
    # verbatim by both the data query and the count query below.
    full_sql = f"""
    SELECT * FROM ({union_sql}) u
    WHERE {outer_sql}
    ORDER BY u.invoice_no ASC, u.poid ASC
    {_sql_limit_suffix(limit_page_length)}
    """
    rows = frappe.db.sql(full_sql, tuple(all_params) + tuple(outer_params), as_dict=True)

    count_sql = f"SELECT COUNT(*) AS total FROM ({union_sql}) u WHERE {outer_sql}"
    total_count = cint((frappe.db.sql(count_sql, tuple(all_params) + tuple(outer_params), as_dict=True) or [{}])[0].get("total") or 0)

    if rows:
        im_ids = list({r["im"] for r in rows if r.get("im")})
        im_names = {}
        if im_ids:
            im_names = {
                d.name: d.full_name
                for d in frappe.db.get_all("IM Master", filters={"name": ["in", im_ids]}, fields=["name", "full_name"])
            }
        for r in rows:
            r["im_full_name"] = im_names.get(r.get("im"))
        # A line split across subcontractors carries every share, so the
        # Contract cell can mark it and the View popup can break it down.
        from inet_app.api.subcontractor_sync import attach_allocations
        attach_allocations(rows, key="po_dispatch")

    return {"rows": rows, "total_count": total_count}


def _pm_level_or_throw():
    # PM level, not admin-only: a PM could reach this before INET PM and
    # INET Admin were split, and the split was not meant to take anything
    # away from a PM except approving a Direct Close.
    roles = set(frappe.get_roles(frappe.session.user))
    required = PM_LEVEL_ROLES
    if not roles & required:
        frappe.throw("Not permitted.", frappe.PermissionError)


_LEGACY_INVOICE_IMPORT_CACHE_KEY = "inet_app:legacy_invoice_import_result"


@frappe.whitelist()
def run_legacy_invoice_import():
    """Kick off the one-time legacy invoice data import (see
    inet_app.patches.import_legacy_invoice_data) as a background job — ~15k
    individual row lookups take a few minutes, too long for a synchronous
    request/response. The Settings page polls get_legacy_invoice_import_status
    for the result. Safe to click more than once; re-running just re-applies
    the same CSV.
    """
    _pm_level_or_throw()
    frappe.cache().delete_value(_LEGACY_INVOICE_IMPORT_CACHE_KEY)
    frappe.enqueue(
        "inet_app.api.pic._run_legacy_invoice_import_job",
        queue="long",
        timeout=1800,
    )
    return {"queued": True}


def _run_legacy_invoice_import_job():
    from inet_app.patches.import_legacy_invoice_data import execute
    result = execute()
    frappe.cache().set_value(_LEGACY_INVOICE_IMPORT_CACHE_KEY, result, expires_in_sec=86400)


@frappe.whitelist()
def get_legacy_invoice_import_status():
    _pm_level_or_throw()
    result = frappe.cache().get_value(_LEGACY_INVOICE_IMPORT_CACHE_KEY)
    return {"done": result is not None, "result": result}


# ── When a line earned its revenue ───────────────────────────────────────
#
# Revenue is recognised when INET invoices the customer for a milestone, and
# the Sales Invoice is the document that says so: `Sales Invoice Item` carries
# `poid` and `milestone`, so the link is exact and a cancelled invoice simply
# stops being a row — no reversal logic to get wrong, and a re-issue lands on
# its own new date.
#
# Everything before the portal started raising invoices has no Sales Invoice
# at all, so a second leg reads the dates the Master Tracker import left. That
# leg shrinks to nothing on its own as new work flows through the invoice; it
# needs no migration and no backfill.
# The imported rungs live in event_dates.legacy_customer_invoiced_date, so
# there is one definition of "the imported invoice date" for every reader.

def submitted_invoice_exists_sql(n, pd="pd", alias="sii_x"):
    """A submitted customer invoice already covers this milestone."""
    return (
        f"EXISTS (SELECT 1 FROM `tabSales Invoice Item` {alias}"
        f" JOIN `tabSales Invoice` si_x ON si_x.name = {alias}.parent AND si_x.docstatus = 1"
        f" WHERE {alias}.poid = {pd}.name AND IFNULL({alias}.milestone, '') = 'MS{n}')"
    )


@frappe.whitelist()
def pic_invoicing_summary(portal_filters=None):
    """Aggregate invoicing summary grouped by PIC status — INET vs Subcon split.

    Returns::
        {
          top: {inet_ms1, subcon_ms1, total_ms1, inet_ms2, subcon_ms2, total_ms2,
                inet_total, subcon_total, grand_total},
          ms1_rows: [{pic_status, row_count, po_amount, invoiced, unbilled,
                      subcon_amt, inet_amt}],
          ms2_rows: same shape,
        }

    Accepted portal_filters keys:
        project_code, site_code, im,
        from_date / to_date  (ms1_applied_date range),
        contract_model       (sm_sub.contract_model),
        ms1_invoice_month    (YYYY-MM, filters MS1 rows only),
        ms2_invoice_month    (YYYY-MM, filters MS2 rows only),
        dispatch_status      (default: hide Cancelled / Closed).
    """
    _pic_role_or_throw()
    pf = _portal_filters_dict(portal_filters)

    # ── Common WHERE (applies to both MS1 and MS2 queries) ──────────────
    where_common = ["1=1", "IFNULL(pd.is_internal_work, 0) = 0", "IFNULL(pd.is_dummy_po, 0) = 0"]
    params_common = []

    for col, key in (
        ("pd.project_code", "project_code"),
        ("pd.site_code",    "site_code"),
        ("pd.im",           "im"),
    ):
        c, p = _sql_in_or_eq(col, pf.get(key))
        if c:
            where_common.append(c)
            params_common.extend(p)

    # The date filter is applied PER MILESTONE further down, not here: each
    # half of this report carries its own money and must be dated by its own
    # invoice, or a line billed MS1 in September and MS2 in October counts
    # both amounts in both months and this report stops agreeing with the
    # Monthly Roll-up beside it.

    if pf.get("contract_model"):
        cm_vals = _ensure_list(pf["contract_model"])
        ph = ", ".join(["%s"] * len(cm_vals))
        where_common.append(f"COALESCE(sm_sub.contract_model, 'Fix & Core') IN ({ph})")
        params_common.extend(cm_vals)

    if pf.get("subcontract"):
        sc_vals = _ensure_list(pf["subcontract"])
        ph = ", ".join(["%s"] * len(sc_vals))
        where_common.append(f"COALESCE(sm_pd.name, sm_sub.name) IN ({ph})")
        params_common.extend(sc_vals)

    if pf.get("dispatch_status"):
        ds_vals = _ensure_list(pf["dispatch_status"])
        ph = ", ".join(["%s"] * len(ds_vals))
        where_common.append(f"IFNULL(pd.dispatch_status,'') IN ({ph})")
        params_common.extend(ds_vals)
    else:
        # "PO Line Canceled" rows are exempted — the summary must keep
        # reporting that bucket even though it auto-carries dispatch_status='Cancelled'.
        where_common.append(f"(IFNULL(pd.dispatch_status,'') != 'Cancelled' OR {_PIC_LINE_CANCELED_SQL})")

    # ── MS1: additional invoice-month filter ─────────────────────────────
    where_ms1 = list(where_common)
    params_ms1 = list(params_common)
    ms1_month_vals = _ensure_list(pf.get("ms1_invoice_month"))
    if ms1_month_vals:
        ph = ", ".join(["%s"] * len(ms1_month_vals))
        _m1c, _m1p = invoiced_in_months_clause(ms1_month_vals, 1)
        if _m1c:
            where_ms1.append(_m1c)
            params_ms1.extend(_m1p)

    # ── MS2: additional invoice-month filter + only rows with an MS2 ─────
    where_ms2 = list(where_common)
    params_ms2 = list(params_common)
    ms2_month_vals = _ensure_list(pf.get("ms2_invoice_month"))
    if ms2_month_vals:
        ph = ", ".join(["%s"] * len(ms2_month_vals))
        _m2c, _m2p = invoiced_in_months_clause(ms2_month_vals, 2)
        if _m2c:
            where_ms2.append(_m2c)
            params_ms2.extend(_m2p)
    where_ms2.append("IFNULL(pd.ms2_amount, 0) > 0")

    # Dated by the CUSTOMER INVOICE, through the definition the whole app
    # shares. This used to filter both halves on pd.ms1_applied_date — a
    # Master Tracker column nothing has written since 2026-09-10, so every
    # figure here read 0.00 for any recent period.
    _c1, _p1 = milestone_invoiced_in_period_clause(1, pf.get("from_date"), pf.get("to_date"))
    if _c1:
        where_ms1.append(_c1)
        params_ms1.extend(_p1)
    _c2, _p2 = milestone_invoiced_in_period_clause(2, pf.get("from_date"), pf.get("to_date"))
    if _c2:
        where_ms2.append(_c2)
        params_ms2.extend(_p2)

    # Invoiced value INSIDE the window, summed from the invoices themselves.
    # Summing pd.ms{n}_invoiced counted a milestone's WHOLE value in whatever
    # month it first appeared, so a milestone billed across two months put
    # all of it in the first and this report stopped matching the roll-up.
    _j1, _jp1, _inv1 = invoiced_amount_in_period_sql(1, pf.get("from_date"), pf.get("to_date"))
    _j2, _jp2, _inv2 = invoiced_amount_in_period_sql(2, pf.get("from_date"), pf.get("to_date"))
    _windowed = bool(pf.get("from_date") or pf.get("to_date"))
    if not _windowed:
        # No window: the join would sum every invoice ever, which is the same
        # number the stored column already holds. Keep the cheap read.
        _j1 = _j2 = ""
        _jp1, _jp2 = [], []
        _inv1, _inv2 = "IFNULL(pd.ms1_invoiced, 0)", "IFNULL(pd.ms2_invoiced, 0)"
    vat_on_invoiced = _vat_on_sql(_inv1)
    vat_on_ms2_invoiced = _vat_on_sql(_inv2)

    # Payout deductions, scaled by the part of the milestone this window
    # invoiced — the same slicing subcon_payout_events_sql applies to the
    # payout itself. One row per line here, so every deduction row counts in
    # full (no per-supplier split on this summary). Zero on a line with none.
    # The INET/Subcon columns divide the invoiced value, so a deduction Paid
    # Out to a third party moves to the outgoing side and the two still sum
    # to what was invoiced.
    _pct_line = "IFNULL(COALESCE(sm_pd.sub_payout_pct, sm_sub.sub_payout_pct), 0)"
    _red1, _red2, _paid1, _paid2 = (
        payout_reduction_sql(_pct_line, n, f"({_inv}) / NULLIF(IFNULL(pd.ms{n}_amount, 0), 0)",
                             sm_name=None, share_sql="1")
        if kind == "red" else
        paid_out_sql(n, f"({_inv}) / NULLIF(IFNULL(pd.ms{n}_amount, 0), 0)",
                     sm_name=None, share_sql="1")
        for kind, n, _inv in (("red", 1, _inv1), ("red", 2, _inv2),
                              ("paid", 1, _inv1), ("paid", 2, _inv2))
    )

    # ── MS1 breakdown query ───────────────────────────────────────────────
    ms1_sql = f"""
    SELECT
      ({_PIC_INITIAL_RULE_SQL.strip()}) AS pic_status,
      COUNT(*) AS row_count,
      SUM(IFNULL(pd.ms1_amount,  0)) AS po_amount,
      SUM({_inv1}) AS invoiced,
      SUM({vat_on_invoiced}) AS vat,
      SUM(IFNULL(pd.ms1_unbilled,0)) AS unbilled,
      SUM({_inv1} * IFNULL(COALESCE(sm_pd.sub_payout_pct,   sm_sub.sub_payout_pct),   0)   / 100 - {_red1} + {_paid1}) AS subcon_amt,
      SUM({_inv1} * COALESCE(sm_pd.inet_margin_pct, sm_sub.inet_margin_pct, 100) / 100 + {_red1} - {_paid1}) AS inet_amt,
      SUM(({_inv1} * IFNULL(COALESCE(sm_pd.sub_payout_pct,   sm_sub.sub_payout_pct),   0)   / 100 - {_red1} + {_paid1}) * ({_TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")})) AS subcon_vat,
      SUM(({_inv1} * COALESCE(sm_pd.inet_margin_pct, sm_sub.inet_margin_pct, 100) / 100 + {_red1} - {_paid1}) * ({_TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")})) AS inet_vat
    {_PIC_FROM_JOIN_LEAN}
    {_j1}
    WHERE {' AND '.join(where_ms1)}
    GROUP BY ({_PIC_INITIAL_RULE_SQL.strip()})
    ORDER BY po_amount DESC
    """

    # ── MS2 breakdown query ───────────────────────────────────────────────
    ms2_sql = f"""
    SELECT
      COALESCE(NULLIF(pd.pic_status_ms2, ''), 'Work Not Done') AS pic_status,
      COUNT(*) AS row_count,
      SUM(IFNULL(pd.ms2_amount,  0)) AS po_amount,
      SUM({_inv2}) AS invoiced,
      SUM({vat_on_ms2_invoiced}) AS vat,
      SUM(IFNULL(pd.ms2_unbilled,0)) AS unbilled,
      SUM({_inv2} * IFNULL(COALESCE(sm_pd.sub_payout_pct,   sm_sub.sub_payout_pct),   0)   / 100 - {_red2} + {_paid2}) AS subcon_amt,
      SUM({_inv2} * COALESCE(sm_pd.inet_margin_pct, sm_sub.inet_margin_pct, 100) / 100 + {_red2} - {_paid2}) AS inet_amt,
      SUM(({_inv2} * IFNULL(COALESCE(sm_pd.sub_payout_pct,   sm_sub.sub_payout_pct),   0)   / 100 - {_red2} + {_paid2}) * ({_TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")})) AS subcon_vat,
      SUM(({_inv2} * COALESCE(sm_pd.inet_margin_pct, sm_sub.inet_margin_pct, 100) / 100 + {_red2} - {_paid2}) * ({_TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")})) AS inet_vat
    {_PIC_FROM_JOIN_LEAN}
    {_j2}
    WHERE {' AND '.join(where_ms2)}
    GROUP BY COALESCE(NULLIF(pd.pic_status_ms2, ''), 'Work Not Done')
    ORDER BY po_amount DESC
    """

    ms1_rows = frappe.db.sql(ms1_sql, tuple(_jp1 + params_ms1), as_dict=True)
    ms2_rows = frappe.db.sql(ms2_sql, tuple(_jp2 + params_ms2), as_dict=True)

    # Split only meaningful for invoiced statuses; zero out everything else.
    _INVOICED = {"Commercial Invoice Closed", "Commercial Invoice Submitted"}
    for r in ms1_rows:
        if r.get("pic_status") not in _INVOICED:
            r["subcon_amt"] = 0.0; r["inet_amt"] = 0.0
            r["subcon_vat"] = 0.0; r["inet_vat"] = 0.0
            r["vat"] = 0.0
    for r in ms2_rows:
        if r.get("pic_status") not in _INVOICED:
            r["subcon_amt"] = 0.0; r["inet_amt"] = 0.0
            r["subcon_vat"] = 0.0; r["inet_vat"] = 0.0
            r["vat"] = 0.0

    # ── Top summary (derived from row aggregates) ─────────────────────────
    inet_ms1   = sum(flt(r.get("inet_amt"))   for r in ms1_rows)
    subcon_ms1 = sum(flt(r.get("subcon_amt")) for r in ms1_rows)
    inet_ms2   = sum(flt(r.get("inet_amt"))   for r in ms2_rows)
    subcon_ms2 = sum(flt(r.get("subcon_amt")) for r in ms2_rows)
    inet_ms1_vat   = sum(flt(r.get("inet_vat"))   for r in ms1_rows)
    subcon_ms1_vat = sum(flt(r.get("subcon_vat")) for r in ms1_rows)
    inet_ms2_vat   = sum(flt(r.get("inet_vat"))   for r in ms2_rows)
    subcon_ms2_vat = sum(flt(r.get("subcon_vat")) for r in ms2_rows)
    total_ms1_vat = inet_ms1_vat + subcon_ms1_vat
    total_ms2_vat = inet_ms2_vat + subcon_ms2_vat

    return {
        "top": {
            "inet_ms1":    round(inet_ms1,   2),
            "subcon_ms1":  round(subcon_ms1, 2),
            "total_ms1":   round(inet_ms1 + subcon_ms1, 2),
            "inet_ms2":    round(inet_ms2,   2),
            "subcon_ms2":  round(subcon_ms2, 2),
            "total_ms2":   round(inet_ms2 + subcon_ms2, 2),
            "inet_total":  round(inet_ms1 + inet_ms2, 2),
            "subcon_total": round(subcon_ms1 + subcon_ms2, 2),
            "grand_total": round(inet_ms1 + subcon_ms1 + inet_ms2 + subcon_ms2, 2),
            "inet_ms1_vat": round(inet_ms1_vat, 2),
            "subcon_ms1_vat": round(subcon_ms1_vat, 2),
            "total_ms1_vat": round(total_ms1_vat, 2),
            "inet_ms2_vat": round(inet_ms2_vat, 2),
            "subcon_ms2_vat": round(subcon_ms2_vat, 2),
            "total_ms2_vat": round(total_ms2_vat, 2),
            "inet_total_vat": round(inet_ms1_vat + inet_ms2_vat, 2),
            "subcon_total_vat": round(subcon_ms1_vat + subcon_ms2_vat, 2),
            "grand_total_vat": round(total_ms1_vat + total_ms2_vat, 2),
            "inet_ms1_total": round(inet_ms1 + inet_ms1_vat, 2),
            "subcon_ms1_total": round(subcon_ms1 + subcon_ms1_vat, 2),
            "total_ms1_total": round(inet_ms1 + subcon_ms1 + total_ms1_vat, 2),
            "inet_ms2_total": round(inet_ms2 + inet_ms2_vat, 2),
            "subcon_ms2_total": round(subcon_ms2 + subcon_ms2_vat, 2),
            "total_ms2_total": round(inet_ms2 + subcon_ms2 + total_ms2_vat, 2),
            "inet_grand_total": round(inet_ms1 + inet_ms2 + inet_ms1_vat + inet_ms2_vat, 2),
            "subcon_grand_total": round(subcon_ms1 + subcon_ms2 + subcon_ms1_vat + subcon_ms2_vat, 2),
            "grand_total_incl_vat": round(
                inet_ms1 + subcon_ms1 + inet_ms2 + subcon_ms2 + total_ms1_vat + total_ms2_vat, 2
            ),
        },
        # Workflow order, so the table reads as the acceptance flow rather than
        # however the GROUP BY happened to come back. `status_order` lets the
        # front-end pad in statuses with no rows without keeping its own copy
        # of the list.
        "ms1_rows": sort_by_pic_status([dict(r) for r in ms1_rows], "pic_status"),
        "ms2_rows": sort_by_pic_status([dict(r) for r in ms2_rows], "pic_status"),
        "status_order": pic_status_order(),
    }


# PO Dispatch.tax_rate — see _TAX_RATE_FRACTION_SQL above.


def _payment_ledger_leg_sql(milestone):
    """One UNION leg (MS1 or MS2) of the payment-ledger queries below.

    Sectioned by ``ms{n}_invoice_month`` (the same field the rest of this
    module calls "Invoicing Month" — matches the PIC Tracker column of the
    same name). ``ms{n}_payment_received_date`` is a separate field, shown
    only as the "Payment Received Date" display column — it's independent
    of which month a line is filed under and is often blank until the
    customer actually pays.
    """
    amt_col = f"pd.ms{milestone}_invoiced"
    invoice_month_col = f"pd.ms{milestone}_invoice_month"
    applied_col = f"pd.ms{milestone}_applied_date"
    received_col = f"pd.ms{milestone}_payment_received_date"
    vat_expr = _TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")
    where = f"""
        IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
        AND {amt_col} IS NOT NULL AND {amt_col} != 0
        AND {invoice_month_col} IS NOT NULL
    """
    return amt_col, invoice_month_col, applied_col, received_col, vat_expr, where


@frappe.whitelist()
def pic_payment_ledger_summary(portal_filters=None):
    """Invoicing ledger, aggregated to month grain — sectioned by Invoicing Month.

    Every MS1/MS2 invoice event (any PO Dispatch line with a nonzero
    ms{1,2}_invoiced) is grouped by its ms{1,2}_invoice_month. VAT is
    derived from tax_rate — there's no stored VAT amount on PO Dispatch.

    Feeds the Invoicing Summary "Payment Ledger" tab's collapsible
    year -> month tree. Year totals are summed client-side from these month
    rows; per-day totals for a given month are fetched lazily by
    pic_payment_ledger_month_detail() only when that month is expanded —
    this endpoint alone stays small (one row per calendar month) regardless
    of how many thousand invoice lines exist.
    """
    _pic_role_or_throw()
    _portal_filters_dict(portal_filters)  # reserved for future filters

    legs = []
    for milestone in (1, 2):
        amt_col, invoice_month_col, _applied_col, _received_col, vat_expr, where = _payment_ledger_leg_sql(milestone)
        legs.append(f"""
          SELECT {invoice_month_col} AS invoice_month, {amt_col} AS amt, ({vat_expr}) AS vat_rate
          FROM `tabPO Dispatch` pd
          WHERE {where}
        """)

    rows = frappe.db.sql(
        f"""
        SELECT DATE_FORMAT(invoice_month, '%%Y-%%m') AS ym,
               COALESCE(SUM(amt), 0) AS invoiced_amount,
               COALESCE(SUM(amt * vat_rate), 0) AS vat_amount
        FROM ({' UNION ALL '.join(legs)}) u
        GROUP BY ym
        ORDER BY ym ASC
        """,
        (),
        as_dict=True,
    )
    out = []
    for r in rows:
        invoiced = flt(r.get("invoiced_amount"))
        vat = flt(r.get("vat_amount"))
        out.append({
            "year_month": r["ym"],
            "invoiced_amount": round(invoiced, 2),
            "vat_amount": round(vat, 2),
            "total_amount": round(invoiced + vat, 2),
        })
    return out


@frappe.whitelist()
def pic_payment_ledger_month_detail(year_month):
    """Per-day totals for one YYYY-MM Invoicing Month.

    Every MS1/MS2 invoice event in that month is bucketed by the day of its
    ms{n}_applied_date (falling back to the invoice month itself when no
    applied date was recorded) and summed — multiple invoice lines applied
    on the same day collapse into one row, they are never listed
    individually. "Payment Received Date" is carried along per bucket only
    when every line in it agrees on the same date; it's a display field,
    not the grouping key, so a mixed bucket just shows blank rather than a
    misleading single date.

    Lazy-loaded by the frontend only when the PIC expands that month's row
    in the Payment Ledger tree — keeps the always-on summary endpoint above
    cheap while still allowing drill-down to per-day totals.
    """
    _pic_role_or_throw()
    year_month = str(year_month or "").strip()
    if len(year_month) != 7 or year_month[4] != "-" or not (year_month[:4] + year_month[5:]).isdigit():
        frappe.throw("year_month must be YYYY-MM")

    legs = []
    params = []
    for milestone in (1, 2):
        amt_col, invoice_month_col, applied_col, received_col, vat_expr, where = _payment_ledger_leg_sql(milestone)
        legs.append(f"""
          SELECT COALESCE({applied_col}, {invoice_month_col}) AS bucket_date,
                 {received_col} AS received_date, {amt_col} AS amt, ({vat_expr}) AS vat_rate
          FROM `tabPO Dispatch` pd
          WHERE {where} AND DATE_FORMAT({invoice_month_col}, '%%Y-%%m') = %s
        """)
        params.append(year_month)

    rows = frappe.db.sql(
        f"""
        SELECT bucket_date,
               MIN(received_date) AS min_received, MAX(received_date) AS max_received,
               COALESCE(SUM(amt), 0) AS invoiced_amount,
               COALESCE(SUM(amt * vat_rate), 0) AS vat_amount
        FROM ({' UNION ALL '.join(legs)}) u
        GROUP BY bucket_date
        ORDER BY bucket_date ASC
        """,
        tuple(params),
        as_dict=True,
    )
    out = []
    for r in rows:
        invoiced = flt(r.get("invoiced_amount"))
        vat = flt(r.get("vat_amount"))
        min_recv, max_recv = r.get("min_received"), r.get("max_received")
        out.append({
            "applied_date": str(r["bucket_date"]) if r.get("bucket_date") else None,
            "payment_received_date": str(min_recv) if min_recv and min_recv == max_recv else None,
            "invoiced_amount": round(invoiced, 2),
            "vat_amount": round(vat, 2),
            "total_amount": round(invoiced + vat, 2),
        })
    return out


@frappe.whitelist()
def get_pic_summary_filter_options():
    """Distinct contract models, invoice months, and subcontracts for the invoicing summary filters."""
    _pic_role_or_throw()
    contract_models = frappe.db.sql(
        """
        SELECT DISTINCT sm.contract_model
        FROM `tabSubcontract Master` sm
        WHERE IFNULL(sm.contract_model, '') != ''
        ORDER BY sm.contract_model
        """,
        as_dict=True,
    )
    # Offered from the same events the filter matches on, so a month can
    # never be listed that selects nothing, nor be missing when it holds
    # invoices.
    months = frappe.db.sql(
        f"""
        SELECT DISTINCT m FROM ({invoiced_month_options_sql()}) t
        WHERE m IS NOT NULL
        ORDER BY m
        """,
        (),
        as_dict=True,
    )
    subcontracts = frappe.db.sql(
        """
        SELECT name, IFNULL(subcontractor_name, name) AS label
        FROM `tabSubcontract Master`
        ORDER BY subcontractor_name, name
        """,
        as_dict=True,
    )
    models = [r.contract_model for r in contract_models]
    if "Fix & Core" not in models:
        models.insert(0, "Fix & Core")
    return {
        "contract_models": models,
        "invoice_months":  [r.m for r in months],
        "subcontracts":    [{"id": r.name, "label": r.label} for r in subcontracts],
    }


# A milestone counts as "resolved enough" to close the whole dispatch once
# it's either actually closed or the invoice has been submitted — matching
# the same definition the Data Integrity report uses (see
# _DATA_INTEGRITY_TERMINAL_MS in command_center.py) so a dispatch that's
# fine by that report's standard is also reachable by these normal write
# paths, not just historically stamped that way by import/legacy bugs.
_PIC_MS_RESOLVED_FOR_CLOSE = {"Commercial Invoice Closed", "Commercial Invoice Submitted"}

_PIC_REJECTED_STATUSES = {"I-BUY Rejected", "ISDP Rejected"}


def _rejection_remark_field(milestone):
    """Where a rejection reason lives for this milestone.

    Same split ``reject_pic_line`` uses: MS1 has a dedicated
    ``pic_rejection_remark``; MS2 has no equivalent, so its general-purpose
    detail remark carries the reason.
    """
    return ("pic_detail_remark_ms2"
            if str(milestone or "MS1").upper() == "MS2" else "pic_rejection_remark")


def _require_rejection_reason(new_status, old_status, remark, milestone, label=None):
    """A rejection has to say why — on every route, not just the Reject button.

    ``reject_pic_line`` has demanded a remark from the start. The generic
    routes did not, and they are how most rejections actually get set: of the
    195 rejected milestones on the production copy only 9 carry a reason, so
    the IM is told to fix something without being told what.

    Only a *transition into* a rejected status is challenged — editing an
    unrelated field on an already-rejected line is left alone. Returns the
    field the reason belongs in, or None when this is not a rejection.
    """
    new_status = (new_status or "").strip()
    if new_status not in _PIC_REJECTED_STATUSES:
        return None
    if new_status == (old_status or "").strip():
        return None
    if not str(remark or "").strip():
        who = (str(label) + ": ") if label else ""
        frappe.throw(
            who + "a reason is required to set " + new_status
            + ". The IM sees this as the correction to make."
        )
    return _rejection_remark_field(milestone)


_PIC_PAID_STATUS = "Commercial Invoice Closed"


def _payment_received_on_close(new_status, old_status, received, label=None, milestone="MS1"):
    """Closing a milestone by hand records the day it was paid.

    Commercial Invoice Closed means the customer has paid. A Payment Entry
    stamps ``ms{n}_payment_received_date`` itself; PIC setting the status by
    hand did not, so 14,656 of 15,186 closed milestones on the production copy
    say "paid" with no date (client decision 3 Nov 2026: the date is required).
    Only a transition INTO Closed is checked. Returns what the field should
    hold: the given date, or None when leaving Closed (no longer paid).
    """
    new_status = (new_status or "").strip()
    old_status = (old_status or "").strip()
    who = (str(label) + ": ") if label else ""
    if new_status == _PIC_PAID_STATUS and old_status != _PIC_PAID_STATUS:
        if not received:
            frappe.throw(who + "enter the payment received date to set "
                         + milestone + " to " + _PIC_PAID_STATUS + ".")
        if getdate(received) > getdate(nowdate()):
            frappe.throw(who + "the payment received date cannot be in the future.")
        return received
    if old_status == _PIC_PAID_STATUS and new_status != _PIC_PAID_STATUS:
        return None
    return received

# dispatch_status values this module auto-manages once a line reaches
# Completed and enters the PIC/invoicing flow — see
# _compute_dispatch_status_from_pic. Anything outside this set (Pending,
# Dispatched, Planned, Backend Assigned, Completed itself, Cancelled) is
# either an earlier stage this module doesn't touch, or Cancelled which is
# handled as its own priority branch.
_PIC_AUTO_MANAGED_DISPATCH_STATUSES = {
    "Partially Submitted", "Submitted", "Partially Closed", "Closed",
}


def _compute_dispatch_status_from_pic(ms1_status, ms2_status, ms2_amount, current_dispatch_status):
    """Auto-derive dispatch_status from MS1/MS2 pic_status, for a line that's
    already Completed and progressing through PIC's invoicing pipeline.

    Priority (first match wins) — deliberately stricter than
    _PIC_MS_RESOLVED_FOR_CLOSE (that set is for a different purpose: whether
    a milestone counts as "locked"/terminal elsewhere, e.g. the Data
    Integrity report). Here, "Submitted" is never good enough to call
    anything "Closed" — only a literal "Commercial Invoice Closed" is:

      1. Either milestone "PO Line Canceled"           -> Cancelled
      2. MS1 Closed AND (MS2 Closed OR MS2 doesn't exist) -> Closed
      3. Exactly one of MS1/MS2 Closed, the other in ANY
         other stage (including Submitted), MS2 exists  -> Partially Closed
      4. Both Submitted, OR MS1 Submitted with no MS2    -> Submitted
      5. Exactly one of MS1/MS2 Submitted (not caught by
         #2/#3 above)                                    -> Partially Submitted
      6. None of the above: if currently sitting in one of THIS function's
         own auto-managed statuses (PIC reopened something that used to
         qualify), fall back to Completed rather than leaving it stale.
         Otherwise leave dispatch_status untouched (returns None).

    Returns the new dispatch_status string, or None if no change is needed.
    """
    ms1 = (ms1_status or "").strip()
    ms2 = (ms2_status or "").strip()
    ms2_exists = flt(ms2_amount or 0) > 0

    if ms1 == "PO Line Canceled" or ms2 == "PO Line Canceled":
        return "Cancelled"

    ms1_closed = ms1 == "Commercial Invoice Closed"
    ms2_closed = ms2 == "Commercial Invoice Closed"
    ms1_submitted = ms1 == "Commercial Invoice Submitted"
    ms2_submitted = ms2 == "Commercial Invoice Submitted"

    if ms1_closed and (ms2_closed or not ms2_exists):
        return "Closed"
    if (ms1_closed or ms2_closed) and ms2_exists:
        return "Partially Closed"
    if (ms1_submitted and ms2_submitted) or (ms1_submitted and not ms2_exists):
        return "Submitted"
    if ms1_submitted or ms2_submitted:
        return "Partially Submitted"

    if (current_dispatch_status or "").strip() in _PIC_AUTO_MANAGED_DISPATCH_STATUSES:
        return "Completed"
    return None


def _apply_pic_rejection_to_work_done(po_dispatch_name, closed_flag):
    """Land a PIC rejection on the line's Work Done, creating one only when the
    line genuinely has none.

    The lookup matches on system_id ALONE, and that is the whole point. It used
    to also filter submission_status == "Confirmation Done", which does not ask
    "does a Work Done exist" but "does one exist in this one state" — so a line
    whose Work Done was blank, Ready for Confirmation, or already PIC Rejected
    fell through to the create branch and gained a second record carrying the
    full line_amount all over again. The record it created was itself
    PIC Rejected, so the next rejection on that line produced a third. Only one
    Work Done may ever exist per line.
    """
    existing = frappe.get_all(
        "Work Done",
        filters={"system_id": po_dispatch_name},
        fields=["name"],
        order_by="creation asc",
        limit=1,
    )
    if existing:
        prev = frappe.db.get_value(
            "Work Done", existing[0].name, "submission_status") or ""
        frappe.db.set_value(
            "Work Done", existing[0].name, "submission_status", "PIC Rejected",
            update_modified=True,
        )
        # submission_status is in TRACKED_FIELDS, but this path wrote it with a
        # bare set_value and logged nothing -- so there was not one single
        # "PIC Rejected" event in the log, and the only record of when a line
        # fell back into operational work was `modified`, which any edit moves.
        _log_submission_status(po_dispatch_name, prev, "PIC Rejected")
        stamp_submission_status_dates(existing[0].name, "PIC Rejected")
        return existing[0].name

    # Genuinely no Work Done (legacy/archive line) — create one so the reject is
    # a real, addressable record the IM can find and resubmit, not a silent
    # no-op. Source is "Backend" because nothing executed here: labelling these
    # "Direct Close" made a system-generated placeholder indistinguishable from
    # an IM closing a line by hand, which is how this bug stayed hidden.
    new_wd = frappe.new_doc("Work Done")
    new_wd.system_id = po_dispatch_name
    new_wd.submission_status = "PIC Rejected"
    new_wd.source = "Backend"
    new_wd.set(closed_flag, 1)
    new_wd.insert(ignore_permissions=True)
    _log_submission_status(po_dispatch_name, "", "PIC Rejected")
    stamp_submission_status_dates(new_wd.name, "PIC Rejected")
    return new_wd.name


from inet_app.api.status_log import stamp_submission_status_dates


def _refuse_unsubmit_confirmed(po_dispatch, new_status, ms_label, poid=None):
    """Stop a confirmed line being parked back at "Work Not Done".

    The IM marks a line Confirmation Done and the handover advances PIC to
    "Under Process to Apply". Setting it back to "Work Not Done" undoes that
    silently: the IM still sees the line as delivered, PIC's own column says
    the work never happened, no rejection reason is recorded and no
    notification goes out. The line then sits in PIC's Pending pile, which
    is where you look for work that has NOT been done -- so nobody looks.
    Twelve lines reached that state on the production copy, each one moved
    there by hand after a correct handover, two of them from as far along as
    Under ISDP.

    Reject exists for this and does it properly: it demands a reason, writes
    PIC Rejected, and puts the line on the IM's PIC Rejected tab.
    """
    if (new_status or "").strip() != "Work Not Done":
        return
    if not frappe.db.exists("Work Done", {"system_id": po_dispatch,
                                          "submission_status": "Confirmation Done"}):
        return
    frappe.throw(
        f"{poid or po_dispatch}: {ms_label} is already confirmed. Use Reject.",
        title="Line already confirmed",
    )


def _log_submission_status(po_dispatch, old_value, new_value):
    """One event per submission_status move, so "how long has this line been
    sitting in operational work done" has a real answer.

    Never raises: a missing audit row must not fail a PIC rejection.
    """
    if (old_value or "") == (new_value or ""):
        return
    try:
        from inet_app.api.status_log import log_status_event
        log_status_event(po_dispatch, "submission_status",
                         old_value or "", new_value or "",
                         entity="Work Done", remark="PIC rejection")
    except Exception:
        frappe.log_error(frappe.get_traceback(), "submission_status log failed")


def _reflect_pic_rejection(po_dispatch_name, closed_flag):
    """Mirror a milestone landing on I-BUY Rejected / ISDP Rejected onto the
    IM's own portal: marks/creates a Work Done record 'PIC Rejected' (same
    as reject_pic_line does) so it shows up on IM Work Done's PIC Rejected
    tab, then notifies the IM. Factored out so update_pic_row and
    bulk_update_pic_status get the same reflection reject_pic_line always
    had — without this, setting one of these two statuses via the generic
    "Bulk Set Status" path (instead of the dedicated Reject action) silently
    skipped both the IM notification and the Work Done record entirely.
    """
    _apply_pic_rejection_to_work_done(po_dispatch_name, closed_flag)
    frappe.db.commit()
    try:
        from inet_app.api.notifications import notify_im_pic_rejected
        notify_im_pic_rejected(po_dispatch_name)
    except Exception:
        pass

# Fields the PIC is allowed to write via update_pic_row. Anything outside this
# allowlist is silently ignored to keep the IM/admin-owned columns safe.
_PIC_WRITABLE = (
    # MS1
    "pic_status", "isdp_owner", "ibuy_owner", "pic_detail_remark", "ms1_applied_date",
    "ms1_invoice_month", "ms1_ibuy_inv_date", "ms1_payment_received_date",
    # MS2
    "pic_status_ms2", "pic_detail_remark_ms2", "ms2_applied_date",
    "ms2_invoice_month", "ms2_ibuy_inv_date", "ms2_payment_received_date",
    # Common
    "pic_rejection_remark",  # required when a milestone moves to a Rejected status
    "ms1_pct", "ms2_pct",  # PIC may override the parsed split
    # Acceptance gates — PIC can correct typos coming from the master tracker
    "sqc_status", "pat_status", "im_rejection_remark",
)
_PIC_WRITABLE_SET = frozenset(_PIC_WRITABLE)


@frappe.whitelist()
def update_pic_row(po_dispatch, fields):
    """Patch one PO Dispatch's PIC fields. Runs validate so amounts recompute."""
    _pic_role_or_throw()
    if not po_dispatch:
        frappe.throw("po_dispatch is required")
    if isinstance(fields, str):
        fields = frappe.parse_json(fields) or {}
    if not isinstance(fields, dict) or not fields:
        frappe.throw("fields payload is required")

    if not frappe.db.exists("PO Dispatch", po_dispatch):
        frappe.throw(f"PO Dispatch not found: {po_dispatch}")
    if cint(frappe.db.get_value("PO Dispatch", po_dispatch, "is_internal_work") or 0):
        frappe.throw("Internal work does not enter the PIC / invoicing flow.")

    doc = frappe.get_doc("PO Dispatch", po_dispatch)
    old_ms1 = (doc.pic_status or "").strip()
    old_ms2 = (doc.pic_status_ms2 or "").strip()
    touched = []
    for k, v in fields.items():
        if k not in _PIC_WRITABLE_SET:
            continue
        if isinstance(v, str):
            v = v.strip() or None
        setattr(doc, k, v)
        touched.append(k)
    if not touched:
        frappe.throw("No writable PIC fields in payload")

    # Sync dispatch_status and Work Done billing_status from PIC status changes
    closed = "Commercial Invoice Closed"
    submitted = "Commercial Invoice Submitted"
    cancelled = "PO Line Canceled"
    new_ms1 = (fields.get("pic_status") or "").strip()
    new_ms2 = (fields.get("pic_status_ms2") or "").strip()
    ms1_touched = "pic_status" in fields
    ms2_touched = "pic_status_ms2" in fields

    # A rejection must carry its reason, whichever route sets it — the
    # dedicated Reject action always has, these generic ones did not.
    for _ms, _was_touched, _old_ms, _new_ms in (
        ("MS1", ms1_touched, old_ms1, new_ms1),
        ("MS2", ms2_touched, old_ms2, new_ms2),
    ):
        if not _was_touched:
            continue
        _require_rejection_reason(
            _new_ms, _old_ms, fields.get(_rejection_remark_field(_ms)),
            _ms, label=(doc.poid or po_dispatch),
        )
        _refuse_unsubmit_confirmed(po_dispatch, _new_ms, _ms,
                                   poid=(doc.poid or po_dispatch))
        _recv = f"ms{_ms[-1]}_payment_received_date"
        doc.set(_recv, _payment_received_on_close(
            _new_ms, _old_ms, doc.get(_recv), label=(doc.poid or po_dispatch), milestone=_ms))
    # Only recompute when this call actually touches a milestone status —
    # eff_ms1/eff_ms2 fall back to the stored value for whichever one this
    # call didn't touch, so a single-milestone update still sees the OTHER
    # milestone's real state. See _compute_dispatch_status_from_pic for the
    # full Closed/Partially Closed/Submitted/Partially Submitted rules.
    if ms1_touched or ms2_touched:
        eff_ms1 = new_ms1 if ms1_touched else old_ms1
        eff_ms2 = new_ms2 if ms2_touched else old_ms2
        new_dispatch_status = _compute_dispatch_status_from_pic(
            eff_ms1, eff_ms2, doc.ms2_amount, doc.dispatch_status
        )
        if new_dispatch_status:
            doc.dispatch_status = new_dispatch_status

    # Manually flipping a milestone to Submitted/Closed here (as opposed to
    # the normal Sales-Invoice-submit flow, which sets pic_status and
    # ms1_invoiced together) would otherwise leave ms1_invoiced/ms2_invoiced
    # at whatever they were before — commonly 0 — while the status claims
    # the milestone is done. Force the invoiced amount to match on a
    # genuine transition so status and money can't drift apart; ms1_unbilled/
    # ms2_unbilled then self-correct via _compute_ms_amounts() in
    # doc.save() below.
    #
    # The stamp runs BOTH WAYS, and neither direction may destroy a partial.
    #
    # Going in, it no longer overwrites a figure that is already there. A line
    # billed 126.00 of 189.00 and then marked Submitted used to have the 126.00
    # replaced by 189.00 — wiping the only record that 63.00 was still owed, on
    # a line whose remaining quantity is invoiced separately.
    #
    # Coming out, it undoes itself the same way it was made: only a figure that
    # IS exactly the milestone (so it looks like this stamp and nothing else),
    # and only when no submitted Sales Invoice stands behind it. Without this
    # the money stayed while the status went back — three POIDs were reported
    # as "showing invoiced but in actual we didn't invoice" for exactly that,
    # and moving the status back in the UI did not clear them. A partial is
    # left alone in both directions.
    for n, touched, old_ms, new_ms in (
        (1, ms1_touched, old_ms1, new_ms1),
        (2, ms2_touched, old_ms2, new_ms2),
    ):
        if not touched or old_ms == new_ms:
            continue
        amount = flt(doc.get(f"ms{n}_amount") or 0)
        invoiced = flt(doc.get(f"ms{n}_invoiced") or 0)
        if new_ms in _PIC_MS_RESOLVED_FOR_CLOSE:
            if not invoiced:
                doc.set(f"ms{n}_invoiced", amount)
        elif old_ms in _PIC_MS_RESOLVED_FOR_CLOSE:
            looks_like_the_stamp = amount > 0 and abs(invoiced - amount) < 0.01
            if looks_like_the_stamp and not flt(
                _calc_invoiced_from_submitted(doc.name)[n - 1]
            ):
                doc.set(f"ms{n}_invoiced", 0)

    billing = None
    if new_ms1 == submitted or new_ms2 == submitted:
        billing = "Invoiced"
    elif new_ms1 == closed or new_ms2 == closed:
        billing = "Closed"
    elif new_ms1 == cancelled or new_ms2 == cancelled:
        billing = "Closed"

    doc.flags.ignore_permissions = True
    doc.save()
    frappe.db.commit()

    # Reflect a NEW transition into I-BUY Rejected / ISDP Rejected onto the
    # IM's own portal — see _reflect_pic_rejection. Gated on old != new so
    # editing some unrelated field on an already-rejected line doesn't
    # re-notify every time.
    if ms1_touched and new_ms1 in _PIC_REJECTED_STATUSES and old_ms1 != new_ms1:
        _reflect_pic_rejection(doc.name, "ms1_closed")
    if ms2_touched and new_ms2 in _PIC_REJECTED_STATUSES and old_ms2 != new_ms2:
        _reflect_pic_rejection(doc.name, "ms2_closed")

    # Derive PO Intake Line's status straight from doc.dispatch_status,
    # already correctly (re)computed above via _compute_dispatch_status_from_pic
    # — this used to run its OWN separate, looser check here (MS1 closed AND
    # (MS2 closed OR *submitted* OR zero)), the exact old rule that made
    # dispatch_status jump straight to Closed on a submitted-not-closed MS2.
    # That meant PO Intake Line could say "Closed" while PO Dispatch
    # correctly said "Partially Closed" — e.g. the PO Dump page's Closed
    # count (which reads po_line_status) silently disagreeing with the
    # actual count of dispatch_status='Closed' lines. po_line_status has no
    # Partially Closed/Submitted/Partially Submitted values of its own, so
    # anything short of the real, literal "Closed" stays unset (None) here.
    if doc.dispatch_status == "Cancelled":
        il_status = "Cancelled"
    elif doc.dispatch_status == "Closed":
        il_status = "Closed"
    else:
        il_status = None
    if doc.po_intake and doc.po_line_no:
        il = frappe.db.exists("PO Intake Line",
            {"parent": doc.po_intake, "po_line_no": doc.po_line_no})
        if il and isinstance(il, str):
            if il_status:
                frappe.db.set_value("PO Intake Line", il, "po_line_status", il_status)
                frappe.db.commit()
            elif ms1_touched or ms2_touched:
                # Neither closed nor cancelled after an explicit status
                # change — if the intake line was previously Closed, reopen
                # it too rather than leaving it stale.
                current_il_status = frappe.db.get_value("PO Intake Line", il, "po_line_status")
                if current_il_status == "Closed":
                    frappe.db.set_value("PO Intake Line", il, "po_line_status", "Completed")
                    frappe.db.commit()

    if billing:
        wd_names = frappe.db.get_all("Work Done", {"system_id": doc.name}, pluck="name")
        for wd_name in wd_names:
            frappe.db.set_value("Work Done", wd_name, "billing_status", billing)
        frappe.db.commit()

    return {
        "po_dispatch": doc.name,
        "poid": doc.poid or doc.name,
        "updated_fields": touched,
        "ms1_amount": flt(doc.ms1_amount),
        "ms2_amount": flt(doc.ms2_amount),
        "ms1_unbilled": flt(doc.ms1_unbilled),
        "ms2_unbilled": flt(doc.ms2_unbilled),
    }


def billable_amount_for(pd_row, name=None):
    """What a PO line can be invoiced for — the Python twin of
    ``billable_amount_sql`` and ``PO Dispatch.billable_amount()``.

    All three must agree, or a percentage computed here will disagree with the
    milestone amounts the document itself derived. ``pd_row`` may be any dict
    or doc; the confirmation fields are read from the database when it does not
    already carry them, since most callers here select a narrow field list.
    """
    from inet_app.inet_app.doctype.po_dispatch.po_dispatch import PODispatch

    get = pd_row.get if hasattr(pd_row, "get") else (lambda k, d=None: getattr(pd_row, k, d))
    line = flt(get("line_amount") or 0)
    if "confirmed_amount" in (pd_row if isinstance(pd_row, dict) else getattr(pd_row, "__dict__", {})):
        confirmed = flt(get("confirmed_amount") or 0)
        action = (get("remaining_qty_action") or "").strip()
    else:
        ref = name or get("name")
        if not ref or not frappe.db.has_column("PO Dispatch", "confirmed_amount"):
            return line
        row = frappe.db.get_value(
            "PO Dispatch", ref, ["confirmed_amount", "remaining_qty_action"], as_dict=True
        ) or {}
        confirmed = flt(row.get("confirmed_amount") or 0)
        action = (row.get("remaining_qty_action") or "").strip()
    if not confirmed:
        return line
    if action == PODispatch.BILL_FULL_ON_ACTION:
        return line or confirmed
    return confirmed


def _write_pic_activity_log(action, milestone, field_changed, new_value, updated, old_values, remark=None):
    """Persist one PIC Activity Log row per touched PO Dispatch.

    The whole batch shares a single ``batch_id`` and ``row_count`` so a
    reviewer can group/sort by batch and see "this user flipped 47 rows in
    one click at HH:MM."

    Also writes the same transitions to PO Status Event, which is the table the
    ageing reports read — it carries ``days_in_previous`` and covers every
    status field in the app, not just PIC's two. Both tables are kept: this one
    records every *action* (including a re-stamp of a value the row already
    held), the event log records every *transition*. The shared batch_id ties a
    row in one to its counterpart in the other.
    """
    if not updated:
        return
    # Hoisted out of the try so the event-log write below still has it if the
    # PIC Activity Log branch raises.
    batch_id = frappe.generate_hash(length=10)
    try:
        performed_at = frappe.utils.now_datetime()
        user = frappe.session.user
        full_name = (
            frappe.db.get_value("User", user, "full_name") if user else None
        ) or user or "Guest"
        row_count = len(updated)
        for entry in updated:
            doc = frappe.get_doc({
                "doctype": "PIC Activity Log",
                "action": action,
                "po_dispatch": entry.get("po_dispatch"),
                "milestone": milestone,
                "field_changed": field_changed,
                "old_value": frappe.utils.cstr(old_values.get(entry.get("po_dispatch"), "") or ""),
                "new_value": frappe.utils.cstr(new_value or ""),
                "user": user,
                "user_full_name": full_name,
                "performed_at": performed_at,
                "batch_id": batch_id,
                "row_count": row_count,
                "remark": (str(remark)[:1000] if remark else None),
            })
            doc.flags.ignore_permissions = True
            doc.insert(ignore_permissions=True)
    except Exception:
        # Audit-trail writes must never block the user's primary action.
        # Surfaced in error log; the bulk update itself already committed.
        frappe.log_error(frappe.get_traceback(), "PIC Activity Log write failed")

    # Same transitions into the event log. log_status_events is itself
    # best-effort per row, so a failure here cannot reach the caller either.
    from inet_app.api.status_log import log_status_events

    log_status_events(
        [
            {
                "po_dispatch": entry.get("po_dispatch"),
                "field_changed": field_changed,
                "old_value": old_values.get(entry.get("po_dispatch"), "") or "",
                "new_value": new_value or "",
            }
            for entry in updated
            if entry.get("po_dispatch")
        ],
        batch_id=batch_id,
        milestone=milestone,
        remark=remark,
        # dispatch_status has its own transitions logged where it is written;
        # a PIC status move must not claim the line changed stage.
        stamp_stage=False,
    )


@frappe.whitelist()
def bulk_update_pic_status(po_dispatches, pic_status, milestone="MS1", remark=None, applied_date=None,
                           payment_received_date=None):
    """Set ``pic_status`` (MS1) or ``pic_status_ms2`` (MS2) on N rows at once.

    ``payment_received_date`` is required when setting Commercial Invoice
    Closed, and written on the rows that move into it.
    """
    _pic_role_or_throw()
    if isinstance(po_dispatches, str):
        try:
            parsed = frappe.parse_json(po_dispatches)
            if isinstance(parsed, (list, tuple)):
                po_dispatches = parsed
        except Exception:
            po_dispatches = [po_dispatches]
    if not isinstance(po_dispatches, (list, tuple)) or not po_dispatches:
        frappe.throw("po_dispatches list is required")

    milestone = str(milestone or "MS1").upper()
    if milestone == "MS2":
        status_field = "pic_status_ms2"
        remark_field = "pic_detail_remark_ms2"
        applied_date_field = "ms2_applied_date"
    else:
        status_field = "pic_status"
        remark_field = "pic_detail_remark"
        applied_date_field = "ms1_applied_date"
    applied_date = str(applied_date).strip() if applied_date else None
    received_field = "ms2_payment_received_date" if milestone == "MS2" else "ms1_payment_received_date"
    payment_received_date = str(payment_received_date).strip() if payment_received_date else None
    if (pic_status or "").strip() == _PIC_PAID_STATUS:
        # Checked once for the whole call, as the rejection reason is.
        _payment_received_on_close(pic_status, "", payment_received_date, milestone=milestone)

    # A rejection must carry its reason. One remark covers the whole bulk
    # call, so this is checked once rather than per row — and it is routed to
    # the rejection field, not the general detail remark, which is where
    # reject_pic_line puts it and where the IM's PIC Rejected tab reads it.
    if (pic_status or "").strip() in _PIC_REJECTED_STATUSES:
        if not str(remark or "").strip():
            frappe.throw(
                "A reason is required to set " + str(pic_status)
                + ". The IM sees this as the correction to make."
            )
        remark_field = _rejection_remark_field(milestone)

    # Snapshot old values up front so the audit log can record before/after.
    names_to_check = [str(n or "").strip() for n in po_dispatches]
    names_to_check = [n for n in names_to_check if n]
    old_values = {}
    if names_to_check:
        for row in frappe.db.sql(
            f"SELECT name, `{status_field}` AS old_status "
            f"FROM `tabPO Dispatch` WHERE name IN ({', '.join(['%s'] * len(names_to_check))})",
            tuple(names_to_check),
            as_dict=True,
        ):
            old_values[row["name"]] = row.get("old_status")

    updated = []
    errors = []
    for name in po_dispatches:
        name = str(name or "").strip()
        if not name:
            continue
        if not frappe.db.exists("PO Dispatch", name):
            errors.append({"po_dispatch": name, "error": "Not found"})
            continue
        # Same guard update_pic_row applies. Reported per row rather than
        # thrown, because one confirmed line must not abort a bulk of fifty.
        try:
            _refuse_unsubmit_confirmed(
                name, pic_status, milestone,
                poid=frappe.db.get_value("PO Dispatch", name, "poid"))
        except frappe.ValidationError as exc:
            errors.append({"po_dispatch": name, "error": str(exc)})
            continue
        if cint(frappe.db.get_value("PO Dispatch", name, "is_internal_work") or 0):
            errors.append({"po_dispatch": name, "error": "Internal work — no PIC flow"})
            continue
        try:
            # Fetch current milestone state up front — dispatch_status must
            # only flip to Closed when BOTH milestones are resolved (this
            # bulk call only ever targets one of them), same rule
            # update_pic_row uses. Naively closing on this one milestone
            # alone was the bug: MS1 → Commercial Invoice Closed used to
            # force dispatch_status=Closed even with MS2 still open.
            pd = frappe.db.get_value("PO Dispatch", name,
                ["pic_status", "pic_status_ms2", "ms1_amount", "ms2_amount",
                 "po_intake", "po_line_no", "dispatch_status"], as_dict=True)
            if not pd:
                errors.append({"po_dispatch": name, "error": "Not found"})
                continue

            old_status = old_values.get(name)
            new_ms1 = pic_status if status_field == "pic_status" else (pd.pic_status or "")
            new_ms2 = pic_status if status_field == "pic_status_ms2" else (pd.pic_status_ms2 or "")

            payload = {status_field: pic_status}
            if remark:
                payload[remark_field] = str(remark)[:8000]
            if applied_date:
                payload[applied_date_field] = applied_date
            if (old_status or "").strip() != (pic_status or "").strip():
                received = _payment_received_on_close(pic_status, old_status, payment_received_date,
                                                      milestone=milestone)
                if received or (old_status or "").strip() == _PIC_PAID_STATUS:
                    payload[received_field] = received
            # Manually bulk-flipping into Submitted/Closed here — as opposed
            # to the normal Sales-Invoice-submit flow, which sets pic_status
            # and ms1_invoiced together — would otherwise leave the invoiced
            # amount at whatever it was before (commonly 0) while the status
            # claims the milestone is done. Force it to match on a genuine
            # transition; this path writes via raw set_value (bypasses
            # doc.save()/_compute_ms_amounts()), so unbilled is set
            # explicitly here too rather than left to recompute itself.
            if pic_status in _PIC_MS_RESOLVED_FOR_CLOSE and (old_status or "").strip() != pic_status:
                amount_field = "ms1_amount" if status_field == "pic_status" else "ms2_amount"
                invoiced_field = "ms1_invoiced" if status_field == "pic_status" else "ms2_invoiced"
                unbilled_field = "ms1_unbilled" if status_field == "pic_status" else "ms2_unbilled"
                payload[invoiced_field] = flt(pd.get(amount_field) or 0)
                payload[unbilled_field] = 0.0
            # See _compute_dispatch_status_from_pic for the full Closed/
            # Partially Closed/Submitted/Partially Submitted priority rules.
            new_dispatch_status = _compute_dispatch_status_from_pic(
                new_ms1, new_ms2, pd.ms2_amount, pd.dispatch_status
            )
            if new_dispatch_status:
                payload["dispatch_status"] = new_dispatch_status
            frappe.db.set_value("PO Dispatch", name, payload, update_modified=True)

            # Derived straight from the effective dispatch_status above (see
            # update_pic_row's identical fix) instead of a separate, looser
            # "MS1 closed AND (MS2 closed OR *submitted* OR zero)" check —
            # that old check let po_line_status say "Closed" while the real
            # dispatch_status correctly said "Partially Closed", which is
            # exactly why PO Dump's Closed count (reads po_line_status)
            # could disagree with the actual dispatch_status='Closed' count.
            effective_dispatch_status = new_dispatch_status or pd.dispatch_status
            if effective_dispatch_status == "Cancelled":
                il_status = "Cancelled"
            elif effective_dispatch_status == "Closed":
                il_status = "Closed"
            else:
                il_status = None
            if pd.po_intake and pd.po_line_no:
                il = frappe.db.exists("PO Intake Line",
                    {"parent": pd.po_intake, "po_line_no": pd.po_line_no})
                if il and isinstance(il, str):
                    if il_status:
                        frappe.db.set_value("PO Intake Line", il, "po_line_status", il_status)
                    else:
                        # Neither closed nor cancelled after this change — if
                        # the intake line was previously Closed, reopen it.
                        current_il_status = frappe.db.get_value("PO Intake Line", il, "po_line_status")
                        if current_il_status == "Closed":
                            frappe.db.set_value("PO Intake Line", il, "po_line_status", "Completed")

            # Reflect a NEW transition into I-BUY Rejected / ISDP Rejected
            # onto the IM's own portal — see _reflect_pic_rejection. Gated
            # on old != new so re-saving an already-rejected status doesn't
            # re-notify every time.
            if pic_status in _PIC_REJECTED_STATUSES and (old_status or "").strip() != pic_status:
                closed_flag = "ms1_closed" if status_field == "pic_status" else "ms2_closed"
                _reflect_pic_rejection(name, closed_flag)

            updated.append({"po_dispatch": name, status_field: pic_status})
        except Exception as e:
            errors.append({"po_dispatch": name, "error": frappe.utils.cstr(e)[:500]})

    if updated:
        _write_pic_activity_log(
            action="Bulk Status Update",
            milestone=milestone,
            field_changed=status_field,
            new_value=pic_status,
            updated=updated,
            old_values=old_values,
            remark=remark,
        )

    frappe.db.commit()

    if updated:
        n = len(updated)
        _make_notification(
            frappe.session.user,
            f"[INFO] Bulk update complete — {n} dispatch(es) moved to '{pic_status}'",
            "PO Dispatch", None,
        )

    return {
        "updated": updated,
        "errors": errors,
        "summary": {
            "total": len(po_dispatches),
            "updated_count": len(updated),
            "error_count": len(errors),
            "field": status_field,
            "value": pic_status,
        },
    }


def _invoice_month_clause(fd, td):
    """WHERE clause + params scoping the ``YYYY-MM`` invoice bucket.

    Both bounds are snapped to whole months — a mid-month ``from``/``to``
    still includes its entire month, so a monthly roll-up never shows a
    partial bar.
    """
    if fd and td:
        return (
            "WHERE m BETWEEN DATE_FORMAT(%s, '%%Y-%%m') AND DATE_FORMAT(%s, '%%Y-%%m')",
            [fd, td],
        )
    if fd:
        return "WHERE m >= DATE_FORMAT(%s, '%%Y-%%m')", [fd]
    if td:
        return "WHERE m <= DATE_FORMAT(%s, '%%Y-%%m')", [td]
    return "", []


def _monthly_invoicing_rows(fd=None, td=None, order="DESC", limit=36):
    """MS1 + MS2 invoiced value grouped by invoicing month.

    Single source of truth for the "Monthly Invoicing Roll-up" figure —
    shared by ``get_pic_dashboard``, ``get_pic_report(kind="monthly")`` and
    the admin PO-vs-invoice trend chart, so all three always reconcile.

    A milestone is invoiced once it reaches "Commercial Invoice Submitted"
    (invoice raised) or "Commercial Invoice Closed" (raised + paid), and its
    value is the FULL ``ms1_amount`` / ``ms2_amount`` — a milestone is never
    partly billed. This deliberately does NOT read ``ms1_invoiced`` /
    ``ms2_invoiced``: those are per-row display fields on the PIC tracker and
    hold bad values left over from earlier testing.

    Milestones that are invoiced but carry no invoicing month cannot be put
    in a bucket and are absent here — ``_undated_invoiced_value()`` in
    command_center reports that residual.
    """
    # Bucketed by the CUSTOMER INVOICE date, the same definition every other
    # period figure uses — the Sales Invoice where there is one, the imported
    # month only for the lines that predate it. Grouping on ms{n}_invoice_month
    # alone left this report 81.00 apart from the PIC summary on the same
    # month, because that column is the fallback, not the answer.
    # One row per INVOICE, bucketed by that invoice's own posting date and
    # carrying its own amount. Bucketing the whole milestone by one date put
    # a milestone billed 54.00 in September and 27.00 in October entirely in
    # September.
    _events = customer_invoice_events_sql()
    invoice_clause, invoice_params = _invoice_month_clause(fd, td)
    order_sql = "ASC" if str(order).upper() == "ASC" else "DESC"
    limit_sql = f"LIMIT {cint(limit)}" if limit else ""
    vat_frac = _TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")
    return frappe.db.sql(
        f"""
        SELECT m AS invoice_month,
               COALESCE(SUM(ms1_inv), 0) AS ms1_invoiced,
               COALESCE(SUM(ms2_inv), 0) AS ms2_invoiced,
               COALESCE(SUM(ms1_inv + ms2_inv), 0) AS total,
               COALESCE(SUM(ms1_vat + ms2_vat), 0) AS vat_amount,
               COALESCE(SUM(ms1_inv + ms2_inv + ms1_vat + ms2_vat), 0) AS total_amount
        FROM (
          SELECT DATE_FORMAT(ev.event_date, '%%Y-%%m') AS m,
                 ev.amount AS ms1_inv, 0 AS ms2_inv,
                 ev.amount * ({vat_frac}) AS ms1_vat, 0 AS ms2_vat
          FROM ({_events}) ev
          JOIN `tabPO Dispatch` pd ON pd.name = ev.po_dispatch
          WHERE ev.milestone = 'MS1' AND ev.event_date IS NOT NULL
            AND {_REPORTING_SCOPE_SQL}
          UNION ALL
          SELECT DATE_FORMAT(ev.event_date, '%%Y-%%m') AS m,
                 0 AS ms1_inv, ev.amount AS ms2_inv,
                 0 AS ms1_vat, ev.amount * ({vat_frac}) AS ms2_vat
          FROM ({_events}) ev
          JOIN `tabPO Dispatch` pd ON pd.name = ev.po_dispatch
          WHERE ev.milestone = 'MS2' AND ev.event_date IS NOT NULL
            AND {_REPORTING_SCOPE_SQL}
        ) u
        {invoice_clause}
        GROUP BY m
        ORDER BY m {order_sql}
        {limit_sql}
        """,
        tuple(invoice_params),
        as_dict=True,
    )


@frappe.whitelist()
def get_pic_dashboard(from_date=None, to_date=None, etag=None):
    """KPIs + bucket counts + monthly invoicing roll-up for the PIC dashboard.

    The date range filters all panels by ``ms1_applied_date`` (the date a
    line entered the invoicing pipeline). Rows without an applied date (e.g.
    "Work Not Done") are excluded when a date range is set.  Clearing the
    filter shows the full pipeline.

    If the caller passes ``etag`` matching the current data version,
    short-circuits with ``{"unchanged": True, "etag": ...}``.
    """
    _pic_role_or_throw()

    current_etag = _dashboard_etag("pic", from_date, to_date)
    if etag and etag == current_etag:
        return {"unchanged": True, "etag": current_etag, "last_updated": _iso_now()}

    payload = pic_dashboard_payload(from_date, to_date)
    payload["etag"] = current_etag
    payload["last_updated"] = _iso_now()
    return payload


@frappe.whitelist()
def get_pic_stage_counts(portal_filters=None):
    """How many lines sit in each of the PIC's 4 pipeline stages — the same
    Pending / Tracker (active) / Closed / Cancelled split the PIC's own nav
    tabs use — under an arbitrary project/date scope.

    Separate from pic_dashboard_payload's own pending/active/closed/cancelled
    counts (used by the PIC's dashboard) because that function's date filter
    is baked into a much larger shared query serving several other panels
    (monthly roll-up, pending-owner breakdown, INET/Subcon split); adding
    project scoping there would have to thread through all of them. This
    mirrors pic_invoicing_summary's own WHERE-clause construction instead —
    same portal_filters shape (project_code, site_code, im, from_date,
    to_date) — so a PM's project/date filter on PIC Overview scopes this
    exactly the same way it already scopes the invoicing and payout
    sections beside it.

    The 4 stages are mutually exclusive and exhaustive by construction (see
    _PIC_STAGE_SQL) — they always sum to total_lines.
    """
    _pic_role_or_throw()
    pf = _portal_filters_dict(portal_filters)

    wheres = ["1=1", "IFNULL(pd.is_internal_work, 0) = 0", "IFNULL(pd.is_dummy_po, 0) = 0"]
    params = []
    for col, key in (("pd.project_code", "project_code"),
                      ("pd.site_code", "site_code"),
                      ("pd.im", "im")):
        c, p = _sql_in_or_eq(col, pf.get(key))
        if c:
            wheres.append(c)
            params.extend(p)
    # Dated by the CUSTOMER INVOICE, through the one definition the whole app
    # shares. This used to filter on pd.ms1_applied_date — a Master Tracker
    # column that nothing has written since 2026-09-10, so every figure here
    # read 0.00 for any recent period while the Monthly Roll-up beside it,
    # which groups by invoice month, showed the real money.
    _inv_c, _inv_p = invoiced_in_period_clause(pf.get("from_date"), pf.get("to_date"))
    if _inv_c:
        wheres.append(_inv_c)
        params.extend(_inv_p)

    row = frappe.db.sql(
        f"""
        SELECT COUNT(*) AS total_lines,
               COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["pending"]} THEN 1 ELSE 0 END), 0) AS pending_count,
               COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["active"]} THEN 1 ELSE 0 END), 0) AS active_count,
               COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["closed"]} THEN 1 ELSE 0 END), 0) AS closed_count,
               COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["cancelled"]} THEN 1 ELSE 0 END), 0) AS cancelled_count
        {_PIC_FROM_JOIN}
        WHERE {" AND ".join(wheres)}
        """,
        tuple(params),
        as_dict=True,
    )
    row = (row[0] if row else {}) or {}
    return {
        "total_lines": cint(row.get("total_lines") or 0),
        "pending_count": cint(row.get("pending_count") or 0),
        "active_count": cint(row.get("active_count") or 0),
        "closed_count": cint(row.get("closed_count") or 0),
        "cancelled_count": cint(row.get("cancelled_count") or 0),
    }


def _pic_acceptance_buckets(extra_where="", extra_params=None):
    """The one correct way to bucket PO Dispatch lines by PIC acceptance status.

    A line contributes to whichever bucket(s) its milestones are ACTUALLY in,
    not just wherever MS1 happens to be:
    - Always one row for MS1's bucket, carrying ms1_amount.
    - If MS2 sits in a DIFFERENT bucket than MS1, ALSO a separate row for
      MS2's bucket, carrying ms2_amount — so a line split across two stages
      (MS1 already Closed, MS2 still Under I-BUY) shows up, and its money,
      in BOTH buckets.
    - If MS2 is in the SAME bucket as MS1, its amount is folded into that one
      MS1 row instead of double-counting the line.

    This must be the ONLY place this logic is written. get_pic_report's
    "pipeline" report used to classify each line ONCE by MS1's status alone
    (a plain GROUP BY on _PIC_INITIAL_RULE_SQL) — cheaper to write, and wrong:
    against real production data it silently dropped every line whose MS2 sat
    in a different bucket (Under I-BUY read 0 instead of 29, Under ISDP 0
    instead of 15, ISDP Rejected 0 instead of 11) and misattributed that MS2
    money into MS1's bucket instead. It disagreed with PICDashboard's own
    Acceptance Pipeline table — which already used this exact query — by 800+
    lines. Both callers now share this one implementation so that can't
    happen again.

    ``extra_where``: an additional ``AND ...`` condition (e.g. a project
    filter or the ms1_applied_date range), applied to BOTH halves of the
    UNION. ``extra_params`` is the matching bind list — passed once here, and
    doubled internally since the condition appears in both SELECTs.
    """
    extra_params = list(extra_params or [])
    rows = frappe.db.sql(
        f"""
        SELECT bucket,
               COUNT(*) AS line_count,
               COALESCE(SUM(ms1_amount), 0) AS ms1_total,
               COALESCE(SUM(ms2_amount), 0) AS ms2_total,
               COALESCE(SUM(ms1_amount + ms2_amount), 0) AS total
        FROM (
          -- MS1 row: always emitted.
          -- If MS2 falls in the same bucket, absorb ms2_amount here so the
          -- line is not double-counted in the UNION below.
          SELECT
            ({_PIC_INITIAL_RULE_SQL.strip()}) AS bucket,
            pd.ms1_amount AS ms1_amount,
            CASE
              WHEN IFNULL(pd.ms2_amount, 0) > 0
                   AND COALESCE(NULLIF(pd.pic_status_ms2,''),'Work Not Done')
                       = ({_PIC_INITIAL_RULE_SQL.strip()})
              THEN pd.ms2_amount
              ELSE 0
            END AS ms2_amount
          {_PIC_FROM_JOIN}
          WHERE IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
            AND (IFNULL(pd.dispatch_status,'') != 'Cancelled' OR {_PIC_LINE_CANCELED_SQL})
          {extra_where}
          UNION ALL
          -- MS2 row: only emitted when ms2_amount > 0 AND its bucket differs
          -- from the MS1 bucket (avoids the same-bucket double-count above).
          SELECT
            COALESCE(NULLIF(pd.pic_status_ms2,''), 'Work Not Done') AS bucket,
            0 AS ms1_amount,
            pd.ms2_amount AS ms2_amount
          {_PIC_FROM_JOIN}
          WHERE IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
            AND (IFNULL(pd.dispatch_status,'') != 'Cancelled' OR {_PIC_LINE_CANCELED_SQL})
            AND IFNULL(pd.ms2_amount, 0) > 0
            AND COALESCE(NULLIF(pd.pic_status_ms2,''),'Work Not Done')
                != ({_PIC_INITIAL_RULE_SQL.strip()})
          {extra_where}
        ) t
        GROUP BY bucket
        """,
        tuple(extra_params) * 2,
        as_dict=True,
    )
    return rows or []


def pic_dashboard_payload(from_date=None, to_date=None):
    """The PIC dashboard figures, with no role guard and no etag handling.

    Split out of ``get_pic_dashboard`` so the admin Commercial dashboard can
    show the same invoicing numbers without demanding the INET PIC role. The
    two screens must never disagree about invoiced / unbilled / INET-vs-Subcon,
    so they share one computation instead of two copies of this SQL.

    Not whitelisted on purpose — callers are responsible for their own access
    check (``get_pic_dashboard`` guards on the PIC roles; the Commercial
    dashboard is admin/PM-facing and intentionally does not).
    """
    fd = getdate(from_date) if from_date else None
    td = getdate(to_date) if to_date else None

    def _ms_window_sql(n, bound="both"):
        """This milestone was invoiced inside the window — one placeholder
        per bound, in the order the caller binds them."""
        ev = customer_invoice_events_sql()
        if bound == "lo":
            test = "ev_w.event_date >= %s"
        elif bound == "hi":
            test = "ev_w.event_date <= %s"
        else:
            test = "ev_w.event_date BETWEEN %s AND %s"
        return (f"pd.name IN (SELECT ev_w.po_dispatch FROM ({ev}) ev_w"
                f" WHERE ev_w.milestone = 'MS{n}' AND {test})")

    # Time-series clauses — applied to monthly + pending-owner panels only.
    # Dated by the customer invoice, like every other period filter in the
    # app; ms1_applied_date is one of the fallbacks inside that definition
    # rather than the question being asked.
    applied_clause = ""
    applied_params = []
    _inv_c, _inv_p = invoiced_in_period_clause(fd, td)
    if _inv_c:
        applied_clause = "AND " + _inv_c
        applied_params = _inv_p

    # Invoice-month conditions for the INET/Subcon split CASE expressions.
    # split_ms1_cond and split_ms2_cond each appear 4 TIMES in the query below
    # (inet_ms1, subcon_ms1, inet_ms1_vat, subcon_ms1_vat use ms1_cond;
    # inet_ms2, subcon_ms2, inet_ms2_vat, subcon_ms2_vat use ms2_cond) — 8
    # insertions total, not the "4 params total" an earlier version of this
    # comment assumed. That miscount meant split_params was always too short
    # the moment a date filter was set — pymysql's mogrify() raises "not
    # enough arguments for format string" the instant a %s placeholder in the
    # rendered SQL has no matching value, which is exactly what "the
    # dashboard breaks when I use a date" looks like.
    #
    # Every one of the 8 insertions wants the SAME date value(s) regardless of
    # whether it's the ms1 or ms2 flavour, so the fix is just "repeat the
    # date args once per insertion" — 2 args/insertion x 8 when both dates
    # are set, 1 x 8 when only one is.
    SPLIT_COND_INSERTIONS = 8
    split_ms1_cond = ""
    split_ms2_cond = ""
    split_params = []
    if fd and td:
        # Scoped by the invoice, like everything else — the stored month is
        # one rung inside that definition, not the question being asked.
        split_ms1_cond = "AND " + _ms_window_sql(1)
        split_ms2_cond = "AND " + _ms_window_sql(2)
        split_params = [fd, td] * SPLIT_COND_INSERTIONS
    elif fd:
        split_ms1_cond = "AND " + _ms_window_sql(1, "lo")
        split_ms2_cond = "AND " + _ms_window_sql(2, "lo")
        split_params = [fd] * SPLIT_COND_INSERTIONS
    elif td:
        split_ms1_cond = "AND " + _ms_window_sql(1, "hi")
        split_ms2_cond = "AND " + _ms_window_sql(2, "hi")
        split_params = [td] * SPLIT_COND_INSERTIONS

    # ── Acceptance buckets — count + 1st/2nd/total amounts per pic_status.
    # See _pic_acceptance_buckets for why this is a dual-milestone UNION, not
    # a plain GROUP BY pd.pic_status.
    bucket_rows = _pic_acceptance_buckets(applied_clause, applied_params)

    # ── Pending approvals by I-Buy / ISDP owner — date scopes the rows.
    pending_ibuy = frappe.db.sql(
        f"""
        SELECT pd.ibuy_owner AS owner,
               COUNT(*) AS line_count,
               COALESCE(SUM(pd.ms1_amount), 0) AS amount_ms1,
               COALESCE(SUM(pd.ms2_amount), 0) AS amount_ms2
        {_PIC_FROM_JOIN}
        WHERE IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
          AND IFNULL(pd.dispatch_status,'') != 'Cancelled'
          AND IFNULL(pd.ibuy_owner,'') != ''
          AND ({_PIC_INITIAL_RULE_SQL.strip()}) = 'Under I-BUY'
          {applied_clause}
        GROUP BY pd.ibuy_owner
        ORDER BY line_count DESC
        LIMIT 50
        """,
        tuple(applied_params),
        as_dict=True,
    )
    pending_isdp = frappe.db.sql(
        f"""
        SELECT pd.isdp_owner AS owner,
               COUNT(*) AS line_count,
               COALESCE(SUM(pd.ms1_amount), 0) AS amount_ms1,
               COALESCE(SUM(pd.ms2_amount), 0) AS amount_ms2
        {_PIC_FROM_JOIN}
        WHERE IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
          AND IFNULL(pd.dispatch_status,'') != 'Cancelled'
          AND IFNULL(pd.isdp_owner,'') != ''
          AND ({_PIC_INITIAL_RULE_SQL.strip()}) = 'Under ISDP'
          {applied_clause}
        GROUP BY pd.isdp_owner
        ORDER BY line_count DESC
        LIMIT 50
        """,
        tuple(applied_params),
        as_dict=True,
    )

    # ── Monthly invoicing roll-up — date scopes the YYYY-MM bucket.
    monthly = _monthly_invoicing_rows(fd, td, order="DESC", limit=36)

    # ── INET vs Subcon split — filtered by invoice month when date range set.
    #
    # A line split across subcontractors comes through ALLOC_JOIN_SQL as one
    # row PER SUPPLIER, each carrying its own payout and margin percentages
    # against its own share of the milestone. Without this a line worked half
    # by an INET crew and half by a subcontractor landed entirely on one side
    # of this chart, at the other side's percentages.
    vat_frac = _TAX_RATE_FRACTION_SQL.format(col="pd.tax_rate")
    # The allocation's own master first, then the line stamp, then the plan —
    # the same precedence the allocation itself was derived with. 100% margin /
    # 0% payout is the INET default for a line with no subcontract at all.
    _inet_pct = "COALESCE(sm_alloc.inet_margin_pct, sm_pd.inet_margin_pct, sm_sub.inet_margin_pct, 100)"
    _sub_pct = "IFNULL(COALESCE(sm_alloc.sub_payout_pct, sm_pd.sub_payout_pct, sm_sub.sub_payout_pct), 0)"

    def _ms_share(n):
        """Milestone n's amount for THIS allocation, not the whole line."""
        return f"IFNULL(pd.ms{n}_amount, 0) * ({ALLOC_SHARE_SQL})"

    _ms1_invoiced = (f"({_PIC_INITIAL_RULE_SQL}) IN "
                     "('Commercial Invoice Closed','Commercial Invoice Submitted')")
    _ms2_invoiced = ("IFNULL(pd.pic_status_ms2,'') IN "
                     "('Commercial Invoice Closed','Commercial Invoice Submitted')")

    # The money split is the INVOICED value inside the window, not the
    # milestone's whole PO amount. Taking the PO amount made this disagree
    # with the Invoiced card and the Monthly Roll-up by whatever part of a
    # milestone was billed in another month.
    _sj1, _sjp1, _samt1 = invoiced_amount_in_period_sql(1, fd, td)
    _sj2, _sjp2, _samt2 = invoiced_amount_in_period_sql(2, fd, td)

    # Payout deductions on this leg, scaled by the part of the milestone the
    # window invoiced: what the subcontractor is no longer paid moves to the
    # INET side, and what is Paid Out to a third party moves from the INET
    # side to the outgoing one. This chart divides INVOICED value between
    # "kept" and "paid out", so the two sides must still sum to what was
    # invoiced — a third party's share goes out with the subcontractor's.
    _leg_sm = "COALESCE(sm_alloc.name, sm_pd.name, sm_sub.name)"

    def _ded(n, kind):
        amt = _samt1 if n == 1 else _samt2
        frac = f"({amt}) / NULLIF(IFNULL(pd.ms{n}_amount, 0), 0)"
        if kind == "red":
            return payout_reduction_sql(_sub_pct, n, frac, sm_name=_leg_sm)
        return paid_out_sql(n, frac, sm_name=_leg_sm)

    def _leg(n, pct, vat=False, adj=""):
        cond = _ms1_invoiced if n == 1 else _ms2_invoiced
        amt = _samt1 if n == 1 else _samt2
        tail = f" * ({vat_frac})" if vat else ""
        # No date clause here: the joined amount is already zero outside the
        # window, so the window cannot be applied twice or forgotten.
        return (f"SUM(CASE WHEN {cond} "
                f"THEN ({amt} * ({ALLOC_SHARE_SQL}) * {pct} / 100{adj}){tail} ELSE 0 END)")

    def _inet_adj(n):
        return f" + {_ded(n, 'red')} - {_ded(n, 'paid')}"

    def _sub_adj(n):
        return f" - {_ded(n, 'red')} + {_ded(n, 'paid')}"

    _split_sql = f"""
        SELECT
          {_leg(1, _inet_pct, adj=_inet_adj(1))} AS inet_ms1,
          {_leg(1, _sub_pct, adj=_sub_adj(1))} AS subcon_ms1,
          {_leg(2, _inet_pct, adj=_inet_adj(2))} AS inet_ms2,
          {_leg(2, _sub_pct, adj=_sub_adj(2))} AS subcon_ms2,
          {_leg(1, _inet_pct, vat=True, adj=_inet_adj(1))} AS inet_ms1_vat,
          {_leg(1, _sub_pct, vat=True, adj=_sub_adj(1))} AS subcon_ms1_vat,
          {_leg(2, _inet_pct, vat=True, adj=_inet_adj(2))} AS inet_ms2_vat,
          {_leg(2, _sub_pct, vat=True, adj=_sub_adj(2))} AS subcon_ms2_vat
        {_PIC_FROM_JOIN_LEAN}
        {ALLOC_JOIN_SQL}
        {_sj1}
        {_sj2}
        WHERE IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
          AND IFNULL(pd.dispatch_status,'') != 'Cancelled'
        """
    # Placeholders now live only in the two joins, in the order they appear.
    split_params = _sjp1 + _sjp2
    # This exact query has no OTHER %s placeholders outside split_ms1_cond /
    # split_ms2_cond, so the query's own placeholder count is a direct,
    # cheap check that split_params still has exactly one value per
    # placeholder — the miscount that broke every date-filtered load of this
    # dashboard was silent until pymysql's mogrify() hit it at request time.
    # Recount here instead of trusting SPLIT_COND_INSERTIONS to stay accurate
    # if this query is edited again.
    assert _split_sql.count("%s") == len(split_params), (
        f"INET/Subcon split query has {_split_sql.count('%s')} placeholders "
        f"but split_params has {len(split_params)} values — a SUM(CASE...) "
        f"was added/removed without updating SPLIT_COND_INSERTIONS above."
    )
    _split = frappe.db.sql(_split_sql, tuple(split_params), as_dict=True)
    _r = (_split[0] if _split else {}) or {}
    _im1  = flt(_r.get("inet_ms1"));  _sm1 = flt(_r.get("subcon_ms1"))
    _im2  = flt(_r.get("inet_ms2"));  _sm2 = flt(_r.get("subcon_ms2"))
    _im1v = flt(_r.get("inet_ms1_vat")); _sm1v = flt(_r.get("subcon_ms1_vat"))
    _im2v = flt(_r.get("inet_ms2_vat")); _sm2v = flt(_r.get("subcon_ms2_vat"))
    _t1v = _im1v + _sm1v; _t2v = _im2v + _sm2v
    inet_subcon = {
        "inet_ms1":    round(_im1,  2), "subcon_ms1":  round(_sm1, 2), "total_ms1":   round(_im1 + _sm1, 2),
        "inet_ms2":    round(_im2,  2), "subcon_ms2":  round(_sm2, 2), "total_ms2":   round(_im2 + _sm2, 2),
        "inet_total":  round(_im1 + _im2, 2),
        "subcon_total": round(_sm1 + _sm2, 2),
        "grand_total": round(_im1 + _sm1 + _im2 + _sm2, 2),
        "inet_ms1_vat": round(_im1v, 2), "subcon_ms1_vat": round(_sm1v, 2), "total_ms1_vat": round(_t1v, 2),
        "inet_ms2_vat": round(_im2v, 2), "subcon_ms2_vat": round(_sm2v, 2), "total_ms2_vat": round(_t2v, 2),
        "inet_total_vat": round(_im1v + _im2v, 2),
        "subcon_total_vat": round(_sm1v + _sm2v, 2),
        "grand_total_vat": round(_t1v + _t2v, 2),
        "inet_ms1_total": round(_im1 + _im1v, 2),
        "subcon_ms1_total": round(_sm1 + _sm1v, 2),
        "total_ms1_total": round(_im1 + _sm1 + _t1v, 2),
        "inet_ms2_total": round(_im2 + _im2v, 2),
        "subcon_ms2_total": round(_sm2 + _sm2v, 2),
        "total_ms2_total": round(_im2 + _sm2 + _t2v, 2),
        "inet_grand_total": round(_im1 + _im2 + _im1v + _im2v, 2),
        "subcon_grand_total": round(_sm1 + _sm2 + _sm1v + _sm2v, 2),
        "grand_total_incl_vat": round(_im1 + _sm1 + _im2 + _sm2 + _t1v + _t2v, 2),
    }

    _kpi_j1, _kpi_jp1, _kpi_inv1 = invoiced_amount_in_period_sql(1, fd, td)
    _kpi_j2, _kpi_jp2, _kpi_inv2 = invoiced_amount_in_period_sql(2, fd, td)

    # ── Top-line KPIs — scoped by date when set.
    # line_count is the "All Lines" tile — every PIC-scoped POID, matching
    # the pending+active+cancelled total. total_invoiced/unbilled stay
    # scoped to non-cancelled lines only — a cancelled PO's amount isn't
    # outstanding revenue, so it must not inflate those money figures.
    kpi = frappe.db.sql(
        f"""
        SELECT
          -- The amount INVOICED, from the invoices themselves. This used to
          -- sum the milestone's PO value for every line
          -- that had reached an invoiced status, so the tile read 241,154.56
          -- against the Monthly Roll-up's 215,903.56 further down the same
          -- screen. The Acceptance Pipeline below still sums PO amounts, and
          -- should: it shows the value standing at each stage, including
          -- stages where nothing has been invoiced at all.
          COALESCE(SUM(CASE WHEN {_NOT_CANCELLED_SQL} THEN {_kpi_inv1} ELSE 0 END), 0)
        + COALESCE(SUM(CASE WHEN {_NOT_CANCELLED_SQL} THEN {_kpi_inv2} ELSE 0 END), 0)
          AS total_invoiced,
          COALESCE(SUM(CASE WHEN {_MS1_NOT_INVOICED_SQL} AND {_NOT_CANCELLED_SQL}
                            THEN IFNULL(pd.ms1_amount, 0) ELSE 0 END), 0) AS unbilled_ms1,
          COALESCE(SUM(CASE WHEN {_MS2_NOT_INVOICED_SQL} AND {_NOT_CANCELLED_SQL}
                            THEN IFNULL(pd.ms2_amount, 0) ELSE 0 END), 0) AS unbilled_ms2,
          COUNT(*) AS line_count,
          COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["pending"]} THEN 1 ELSE 0 END), 0) AS pending_count,
          COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["active"]} THEN 1 ELSE 0 END), 0) AS active_count,
          COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["closed"]} THEN 1 ELSE 0 END), 0) AS closed_count,
          COALESCE(SUM(CASE WHEN {_PIC_STAGE_SQL["cancelled"]} THEN 1 ELSE 0 END), 0) AS cancelled_count
        {_PIC_FROM_JOIN}
        {_kpi_j1}
        {_kpi_j2}
        WHERE IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0
        {applied_clause}
        """,
        tuple(_kpi_jp1 + _kpi_jp2 + applied_params),
        as_dict=True,
    )
    kpi = (kpi[0] if kpi else {}) or {}

    return {
        "from_date": str(fd) if fd else None,
        "to_date": str(td) if td else None,
        "kpi": {
            "total_invoiced": flt(kpi.get("total_invoiced") or 0),
            "unbilled_ms1": flt(kpi.get("unbilled_ms1") or 0),
            "unbilled_ms2": flt(kpi.get("unbilled_ms2") or 0),
            "line_count": cint(kpi.get("line_count") or 0),
            "pending_count": cint(kpi.get("pending_count") or 0),
            "active_count": cint(kpi.get("active_count") or 0),
            "closed_count": cint(kpi.get("closed_count") or 0),
            "cancelled_count": cint(kpi.get("cancelled_count") or 0),
        },
        "buckets": bucket_rows,
        "pending_ibuy": pending_ibuy,
        "pending_isdp": pending_isdp,
        "monthly": monthly,
        "inet_subcon": inet_subcon,
    }


# Row-bounded reports return the true match count alongside the page of rows,
# so the UI can say "5,000 of 11,842" instead of quietly presenting a truncated
# list — and its totals row — as if it were the whole answer.
# The PIC's preferred reading order for these 11 statuses — terminal/closed
# state first, working backward through the pipeline to untouched last. This
# is a business preference, not the pic_status field's own option order (that
# reads Work-Not-Done-first, which is the workflow order but not how PIC
# wants to SEE it) — PICDashboard.jsx's BUCKET_ORDER already uses exactly
# this sequence; keep the two in sync if either changes.
PIC_STATUS_ORDER = [
    "Commercial Invoice Closed",
    "Commercial Invoice Submitted",
    "Ready for Invoice",
    "Under I-BUY",
    "Under ISDP",
    "Under Process to Apply",
    "I-BUY Rejected",
    "ISDP Rejected",
    "PO Line Canceled",
    "PO Need to Cancel",
    "Work Not Done",
]


def pic_status_order():
    """The PIC statuses in the PIC's preferred display order — see
    PIC_STATUS_ORDER. A plain accessor (rather than inlining the constant at
    each call site) so every caller — the pipeline report, the invoicing
    summary, and the status_order sent to the frontend — reads one place."""
    return list(PIC_STATUS_ORDER)


def sort_by_pic_status(rows, key):
    """Order aggregate rows by the PIC workflow. Unknown statuses keep their
    relative position at the end rather than being dropped."""
    order = {st: i for i, st in enumerate(pic_status_order())}
    return sorted(rows or [], key=lambda r: order.get((r.get(key) or "").strip(), len(order)))


PIC_REPORT_DEFAULT_LIMIT = 500


def _pic_report_limit(limit):
    """Rows to fetch. 0 (or "0"/"all") means unlimited; anything else clamps."""
    if limit in (None, ""):
        return PIC_REPORT_DEFAULT_LIMIT
    if str(limit).strip().lower() == "all":
        return 0
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return PIC_REPORT_DEFAULT_LIMIT
    if n <= 0:
        return 0
    return min(n, 50000)


def _pic_report_count(from_join, where_sql, params):
    row = frappe.db.sql(f"SELECT COUNT(*) {from_join} WHERE {where_sql}", tuple(params))
    return cint(row[0][0]) if row else 0


@frappe.whitelist()
def get_pic_report(kind="pipeline", from_date=None, to_date=None, project_code=None, owner=None, limit=None):
    """Canned PIC reports — exposed as a single endpoint to keep the FE simple.

    Each report has its own column shape (returned in ``columns``) so the
    front-end can render the table generically and download CSV without
    keeping the column list in sync.

    ``kind``:
      - ``pipeline``    — bucket breakdown (lines + MS1/MS2 amounts).
      - ``monthly``     — invoicing roll-up by month from MS1/MS2 invoice month.
      - ``aging``       — POIDs in Under I-BUY / Under ISDP with days_since_applied.
      - ``closed``      — POIDs that reached Commercial Invoice Closed (date-bounded).
      - ``rejected``    — POIDs in I-BUY Rejected / ISDP Rejected.
    """
    _pic_role_or_throw()
    kind = (kind or "pipeline").lower()
    fd = getdate(from_date) if from_date else None
    td = getdate(to_date) if to_date else None

    project_clause = ""
    project_params = []
    if project_code:
        c, p = _sql_in_or_eq("pd.project_code", project_code)
        if c:
            project_clause = f" AND {c}"
            project_params = list(p)

    lim = _pic_report_limit(limit)

    if kind == "pipeline":
        # PIC's preferred reading order — see PIC_STATUS_ORDER.
        pipeline_order = pic_status_order()

        # Same dual-milestone bucketing pic_dashboard_payload uses for
        # PICDashboard's own Acceptance Pipeline table — this used to be a
        # simpler (and wrong) MS1-only GROUP BY; see _pic_acceptance_buckets'
        # docstring for exactly how and by how much that disagreed with the
        # dashboard.
        pipeline_rows = _pic_acceptance_buckets(project_clause, project_params)

        # A status with zero lines is still useful information — nothing is
        # stuck there — so it gets a zero-value row rather than disappearing.
        # Same convention PICDashboard's own Acceptance Pipeline table and the
        # Invoicing Summary's per-status tables already use.
        by_bucket = {r["bucket"]: r for r in pipeline_rows}
        padded_rows = [
            by_bucket.get(status) or {
                "bucket": status, "line_count": 0, "ms1_total": 0, "ms2_total": 0, "total": 0,
            }
            for status in pipeline_order
        ]
        # Any bucket value outside the known list (should not happen — see
        # _PIC_INITIAL_RULE_SQL) still appends rather than being dropped.
        padded_rows += [r for r in pipeline_rows if r["bucket"] not in pipeline_order]

        return {
            "kind": kind,
            "columns": [
                {"key": "bucket", "label": "PIC Status"},
                {"key": "line_count", "label": "Lines", "numeric": True},
                {"key": "ms1_total", "label": "MS1 Amount", "numeric": True, "money": True},
                {"key": "ms2_total", "label": "MS2 Amount", "numeric": True, "money": True},
                {"key": "total", "label": "Total", "numeric": True, "money": True},
            ],
            "rows": padded_rows,
        }

    if kind == "monthly":
        # Optional date scope on the YYYY-MM bucket. Unlimited — the dashboard
        # panel caps at 36 months, the report does not.
        return {
            "kind": kind,
            "columns": [
                {"key": "invoice_month", "label": "Invoicing Month"},
                {"key": "ms1_invoiced", "label": "MS1 Invoiced", "numeric": True, "money": True},
                {"key": "ms2_invoiced", "label": "MS2 Invoiced", "numeric": True, "money": True},
                {"key": "total", "label": "Total (excl. VAT)", "numeric": True, "money": True},
                {"key": "vat_amount", "label": "VAT Amount", "numeric": True, "money": True},
                {"key": "total_amount", "label": "Total (incl. VAT)", "numeric": True, "money": True},
            ],
            "rows": _monthly_invoicing_rows(fd, td, order="DESC", limit=None),
        }

    if kind == "aging":
        # POIDs sitting in Under I-BUY / Under ISDP, with days since applied.
        owner_clause = ""
        owner_params = []
        if owner:
            owner_clause = " AND pd.isdp_owner = %s"
            owner_params = [owner]
        aging_where = (
            "IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0 "
            "AND IFNULL(pd.dispatch_status,'') != 'Cancelled' "
            "AND pd.pic_status IN ('Under I-BUY', 'Under ISDP') "
            "AND pd.ms1_applied_date IS NOT NULL "
            f"{project_clause} {owner_clause}"
        )
        aging_params = project_params + owner_params
        return {
            "kind": kind,
            "columns": [
                {"key": "poid", "label": "POID"},
                {"key": "po_no", "label": "PO No"},
                {"key": "project_code", "label": "Project"},
                {"key": "site_code", "label": "DUID"},
                {"key": "pic_status", "label": "PIC Status"},
                {"key": "isdp_owner", "label": "ISDP Owner"},
                {"key": "ms1_applied_date", "label": "Applied"},
                {"key": "days_since_applied", "label": "Days Aging", "numeric": True},
                {"key": "ms1_amount", "label": "MS1 Amount", "numeric": True, "money": True},
            ],
            "rows": frappe.db.sql(
                f"""
                SELECT pd.poid AS poid,
                       pd.po_no, pd.project_code, pd.site_code,
                       pd.pic_status,
                       pd.isdp_owner,
                       pd.ms1_applied_date,
                       DATEDIFF(CURDATE(), pd.ms1_applied_date) AS days_since_applied,
                       pd.ms1_amount
                {_PIC_FROM_JOIN}
                WHERE {aging_where}
                ORDER BY days_since_applied DESC
                {f"LIMIT {lim}" if lim else ""}
                """,
                tuple(aging_params),
                as_dict=True,
            ),
            "total": _pic_report_count(_PIC_FROM_JOIN, aging_where, aging_params),
            "limit": lim,
        }

    if kind == "closed":
        # POIDs that reached Commercial Invoice Closed.
        # Date scope on ms1_payment_received_date when set, else ms1_invoice_month.
        date_clause = ""
        date_params = []
        if fd and td:
            date_clause = "AND COALESCE(pd.ms1_payment_received_date, pd.ms1_invoice_month) BETWEEN %s AND %s"
            date_params = [fd, td]
        elif fd:
            date_clause = "AND COALESCE(pd.ms1_payment_received_date, pd.ms1_invoice_month) >= %s"
            date_params = [fd]
        elif td:
            date_clause = "AND COALESCE(pd.ms1_payment_received_date, pd.ms1_invoice_month) <= %s"
            date_params = [td]
        # Built once and used by both the row page and the count, so the
        # "N of M" can never describe a different query than the rows.
        closed_where = (
            "IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0 "
            "AND pd.pic_status = 'Commercial Invoice Closed' "
            f"{project_clause} {date_clause}"
        )
        closed_params = project_params + date_params
        return {
            "kind": kind,
            "columns": [
                {"key": "poid", "label": "POID"},
                {"key": "po_no", "label": "PO No"},
                {"key": "project_code", "label": "Project"},
                {"key": "site_code", "label": "DUID"},
                {"key": "ms1_invoice_month", "label": "Invoice Month"},
                {"key": "ms1_payment_received_date", "label": "Payment Received"},
                {"key": "ms1_amount", "label": "MS1 Amount", "numeric": True, "money": True},
                {"key": "ms2_amount", "label": "MS2 Amount", "numeric": True, "money": True},
                {"key": "total", "label": "Total", "numeric": True, "money": True},
            ],
            "rows": frappe.db.sql(
                f"""
                SELECT pd.poid, pd.po_no, pd.project_code, pd.site_code,
                       pd.ms1_invoice_month,
                       pd.ms1_payment_received_date,
                       pd.ms1_amount,
                       pd.ms2_amount,
                       (pd.ms1_amount + pd.ms2_amount) AS total
                {_PIC_FROM_JOIN}
                WHERE {closed_where}
                ORDER BY pd.ms1_payment_received_date DESC, pd.ms1_invoice_month DESC
                {f"LIMIT {lim}" if lim else ""}
                """,
                tuple(closed_params),
                as_dict=True,
            ),
            "total": _pic_report_count(_PIC_FROM_JOIN, closed_where, closed_params),
            "limit": lim,
        }

    if kind == "rejected":
        rejected_where = (
            "IFNULL(pd.is_internal_work, 0) = 0 AND IFNULL(pd.is_dummy_po, 0) = 0 "
            "AND pd.pic_status IN ('I-BUY Rejected', 'ISDP Rejected') "
            "AND IFNULL(pd.dispatch_status,'') NOT IN ('Cancelled','Closed') "
            f"{project_clause}"
        )
        return {
            "kind": kind,
            "columns": [
                {"key": "poid", "label": "POID"},
                {"key": "po_no", "label": "PO No"},
                {"key": "project_code", "label": "Project"},
                {"key": "site_code", "label": "DUID"},
                {"key": "pic_status", "label": "Rejected At"},
                {"key": "isdp_owner", "label": "ISDP Owner"},
                {"key": "im_rejection_remark", "label": "IM Rejection Remark"},
                {"key": "pic_detail_remark", "label": "PIC Note"},
                {"key": "ms1_amount", "label": "MS1 Amount", "numeric": True, "money": True},
            ],
            "rows": frappe.db.sql(
                f"""
                SELECT pd.poid, pd.po_no, pd.project_code, pd.site_code,
                       pd.pic_status,
                       pd.isdp_owner,
                       pd.im_rejection_remark,
                       pd.pic_detail_remark,
                       pd.ms1_amount
                {_PIC_FROM_JOIN}
                WHERE {rejected_where}
                ORDER BY pd.modified DESC
                {f"LIMIT {lim}" if lim else ""}
                """,
                tuple(project_params),
                as_dict=True,
            ),
            "total": _pic_report_count(_PIC_FROM_JOIN, rejected_where, project_params),
            "limit": lim,
        }

    frappe.throw(f"Unknown report kind: {kind}")


@frappe.whitelist()
def get_pic_capability():
    """FE bootstrap: tells the SPA whether the current session is a PIC."""
    roles = set(frappe.get_roles(frappe.session.user))
    return {
        "is_pic": bool(roles & {"INET PIC"}),
        "is_admin": bool(roles & PM_LEVEL_ROLES),
    }


@frappe.whitelist()
def create_sales_invoice_from_pic(po_dispatch=None, milestone=None):
    """Create an ERPNext Sales Invoice (draft) from one or many PO Dispatches.

    ``po_dispatch`` can be a single name or a JSON list of names.  Each becomes
    one item row in the same Sales Invoice.

    Does NOT change PIC status — status changes to 'Commercial Invoice Submitted'
    only when the Sales Invoice is submitted.
    """
    _pic_role_or_throw()
    # Accept single string or JSON list
    if isinstance(po_dispatch, str) and po_dispatch.strip().startswith("["):
        po_dispatch = frappe.parse_json(po_dispatch)
    if isinstance(po_dispatch, list):
        dispatch_list = po_dispatch
    else:
        dispatch_list = [po_dispatch]

    dispatch_list = [d for d in dispatch_list if d]
    if not dispatch_list:
        frappe.throw("po_dispatch is required")

    milestone = (milestone or "").strip().upper()
    if milestone and milestone not in ("MS1", "MS2"):
        frappe.throw("milestone must be MS1 or MS2")

    # Validate all dispatches exist, then auto-detect milestone from the first
    # Ready row if not explicitly provided.  All rows must be Ready for the same
    # milestone.
    pds_raw = []
    first_customer = None
    for dname in dispatch_list:
        if not frappe.db.exists("PO Dispatch", dname):
            frappe.throw(f"PO Dispatch {dname} not found.")
        pd = frappe.db.get_value("PO Dispatch", dname, "*", as_dict=True)
        if not pd:
            frappe.throw(f"PO Dispatch {dname} not found.")
        if cint(pd.get("is_internal_work") or 0):
            frappe.throw(f"{dname} is internal work — it cannot be invoiced.")
        pds_raw.append(pd)

    # Resolve the Ready milestone(s) per row. When the caller already picked
    # a milestone we still validate that the row is Ready for *that*
    # milestone; when auto-detecting we let each row use whichever
    # milestone(s) are Ready.
    pds = []          # (doc_dict, milestone, amount)
    resolved = []     # (pd, dname, milestone, amount) — before the draft-conflict check
    for pd in pds_raw:
        dname = pd["name"]
        ms1_s = (pd.get("pic_status") or "").strip()
        ms2_s = (pd.get("pic_status_ms2") or "").strip()
        # What is still to be billed, not the milestone total. They were the
        # same figure while a milestone was only ever invoiced once — but a
        # line confirmed short and later topped up ("add to confirmation")
        # raises ms1_amount above what has already gone out, and billing the
        # total again double-bills the part already invoiced. ms1_unbilled is
        # kept by PO Dispatch.validate() as amount minus invoiced, so it is the
        # figure that stays right through every top-up.
        ms1_amt = flt(pd.get("ms1_amount") or 0)
        ms2_amt = flt(pd.get("ms2_amount") or 0)
        if flt(pd.get("ms1_invoiced") or 0) > 0:
            ms1_amt = max(flt(pd.get("ms1_unbilled") or 0), 0)
        if flt(pd.get("ms2_invoiced") or 0) > 0:
            ms2_amt = max(flt(pd.get("ms2_unbilled") or 0), 0)

        row_entries = []  # [(milestone, amount), ...] — usually 1, can be 2

        if milestone:
            # Explicit milestone — validate that specific one
            row_milestone = milestone.upper()
            if row_milestone == "MS1":
                ready = ms1_s == "Ready for Invoice" and ms1_amt > 0
                cur = ms1_s
                row_amount = ms1_amt
            else:
                ready = ms2_s == "Ready for Invoice" and ms2_amt > 0
                cur = ms2_s
                row_amount = ms2_amt

            if cur in ("Commercial Invoice Submitted", "Commercial Invoice Closed"):
                # Already invoiced for this milestone — try the other one
                if row_milestone == "MS1" and ms2_s == "Ready for Invoice" and ms2_amt > 0:
                    row_entries.append(("MS2", ms2_amt))
                elif row_milestone == "MS2" and ms1_s == "Ready for Invoice" and ms1_amt > 0:
                    row_entries.append(("MS1", ms1_amt))
                # else: both already invoiced or the other isn't ready — nothing to add
            elif ready:
                row_entries.append((row_milestone, row_amount))
        else:
            # Auto-detect: include EVERY milestone that's currently Ready for
            # Invoice — normally just one, but if a row has both MS1 and MS2
            # flagged Ready at the same time, both go onto the invoice as
            # two separate lines rather than picking one and silently
            # dropping the other.
            if ms1_s == "Ready for Invoice" and ms1_amt > 0:
                row_entries.append(("MS1", ms1_amt))
            if ms2_s == "Ready for Invoice" and ms2_amt > 0:
                row_entries.append(("MS2", ms2_amt))

        if not row_entries:
            continue

        customer = pd.get("customer")
        if not customer or not frappe.db.exists("Customer", customer):
            frappe.throw(f"{dname}: Customer '{customer}' not found.")

        if first_customer is None:
            first_customer = customer
        elif customer != first_customer:
            frappe.throw(
                f"All lines must have the same customer. "
                f"'{dname}' has '{customer}', expected '{first_customer}'."
            )

        for row_milestone, row_amount in row_entries:
            if row_amount > 0:
                resolved.append((pd, dname, row_milestone, row_amount))

    if not resolved:
        frappe.throw("No valid lines to invoice after filtering.")

    # Hard block: creating a Sales Invoice never changes pic_status (only
    # submitting one does), so a row can sit at "Ready for Invoice"
    # indefinitely even after a draft already exists for it — without this
    # check, clicking Create again would silently spin up a duplicate draft
    # for the same POID/milestone. One batched query for the whole
    # selection, not one per row (see _batch_draft_invoices_by_milestone).
    existing_drafts = _batch_draft_invoices_by_milestone([dname for _, dname, _, _ in resolved])
    conflicts = []
    for pd, dname, row_milestone, _ in resolved:
        si_name = existing_drafts.get((dname, row_milestone))
        if si_name:
            conflicts.append(f"{pd.get('poid') or dname} ({row_milestone}) → draft {si_name}")
    if conflicts:
        frappe.throw(
            "Can't create — a draft invoice already exists for: " + "; ".join(conflicts) +
            ". Delete or cancel the existing draft first, then try again."
        )

    pds = [(pd, m, a) for pd, _, m, a in resolved]

    # If we auto-detected, the batch milestone is the first row's choice
    if not milestone:
        milestone = pds[0][1]

    if not frappe.db.exists("DocType", "Sales Invoice"):
        frappe.throw("Sales Invoice doctype not found — ERPNext may not be installed.")

    tax_template = frappe.db.get_single_value("INET Settings", "sales_tax_template")

    # DUID and project ride along as accounting dimensions so revenue can be
    # filtered by site and project in the General Ledger, the same way the
    # subcontractor side already does it (see create_purchase_order_from_pic).
    # Both are Link fields, but PO Dispatch stores site_code / project_code as
    # plain text — a value with no master record would fail Link validation and
    # take the whole invoice down, so only values that really exist are set.
    real_duids = set(frappe.db.get_all(
        "DUID Master",
        filters={"name": ["in", sorted({(pd.get("site_code") or "") for pd, _m, _a in pds} - {""}) or [""]]},
        pluck="name",
    ))
    real_projects = set(frappe.db.get_all(
        "Project Control Center",
        filters={"name": ["in", sorted({(pd.get("project_code") or "") for pd, _m, _a in pds} - {""}) or [""]]},
        pluck="name",
    ))

    qty_precision = get_field_precision(
        frappe.get_meta("Sales Invoice Item").get_field("qty")
    )

    total_amount = 0
    try:
        si = frappe.new_doc("Sales Invoice")
        si.customer = first_customer
        si.company = frappe.defaults.get_user_default("Company") or frappe.defaults.get_global_default("company")
        si.due_date = frappe.utils.add_days(frappe.utils.nowdate(), 30)
        if tax_template:
            si.taxes_and_charges = tax_template
            # Server-side creation doesn't auto-fetch template rows (that's
            # form JS behaviour) — append them so VAT is actually applied.
            from erpnext.controllers.accounts_controller import get_taxes_and_charges
            for tax in get_taxes_and_charges("Sales Taxes and Charges Template", tax_template) or []:
                si.append("taxes", tax)
        for pd, row_milestone, amount in pds:
            dname = pd["name"]
            item_code = pd.get("item_code") or "Service"
            if not frappe.db.exists("Item", item_code):
                item_code = "Service"
            # Scale qty proportionally so qty × rate = milestone amount.
            # Rounded to the qty FIELD's own precision, never a hardcoded one:
            # ERPNext recomputes amount from the stored (rounded) qty and drops
            # any amount passed in, so rounding finer than the field can hold
            # silently produces a different amount than the milestone figure.
            # See _ensure_qty_precision in setup.py, which raises that to 6.
            ms_pct = flt(pd.get("ms1_pct" if row_milestone == "MS1" else "ms2_pct") or 0)
            full_qty = flt(pd.get("qty") or 1)
            full_rate = flt(pd.get("rate") or amount)
            # Derived from the milestone amount, not from the ORDERED qty.
            # Scaling the ordered qty by the milestone percentage was right
            # only while every line was worth its full PO value: on a line
            # where the IM confirmed a reduced quantity, ms1_amount is already
            # re-based on the confirmed amount, so ordered-qty x pct x rate
            # invoiced the full PO value instead of the confirmed one
            # (a 1-qty line confirmed at 0.5 billed 70.00 rather than 35.00).
            # amount / rate makes qty x rate equal the milestone amount by
            # construction, which is what ERPNext recomputes from anyway, and
            # is identical to the old result whenever nothing was confirmed short.
            if full_rate:
                scaled_qty = flt(amount / full_rate, qty_precision)
            elif ms_pct > 0:
                scaled_qty = flt(full_qty * ms_pct / 100.0, qty_precision)
            else:
                scaled_qty = full_qty
            duid = (pd.get("site_code") or "").strip()
            project = (pd.get("project_code") or "").strip()
            si.append("items", {
                "item_code": item_code,
                "qty": scaled_qty,
                "rate": full_rate,
                "amount": amount,
                "poid": dname,
                "milestone": row_milestone,
                ACCOUNTING_DUID_FIELDNAME: duid if duid in real_duids else None,
                "project_control_center": project if project in real_projects else None,
            })
            total_amount += amount
        si.save(ignore_permissions=True)
        inv_name = si.name
    except Exception as e:
        frappe.log_error(f"Sales Invoice creation failed: {e}")
        frappe.throw(f"Failed to create Sales Invoice: {str(e)}")

    # Summarise milestone mix (e.g. "MS1" or "MS1+MS2")
    ms_set = sorted({m for _, m, _ in pds})
    milestone_summary = "+".join(ms_set) if ms_set else milestone

    return {
        "sales_invoice": inv_name,
        "line_count": len(pds),
        "milestone": milestone_summary,
        "amount": total_amount,
        "invoice_url": f"/app/sales-invoice/{inv_name}",
    }


def _calc_invoiced_from_submitted(pd_name, excluding_invoice=None):
    """Sum item.amount from all *submitted* Sales Invoices for a POID, split by milestone.

    Returns (ms1_total, ms2_total) as floats.
    """
    filters = {"poid": pd_name, "docstatus": 1}
    si_names = frappe.db.get_all(
        "Sales Invoice Item",
        filters=filters,
        fields=["parent", "amount", "milestone"],
    )
    ms1_total = 0.0
    ms2_total = 0.0
    for row in si_names:
        if excluding_invoice and row.parent == excluding_invoice:
            continue
        ms = (row.get("milestone") or "").strip().upper()
        amt = flt(row.amount or 0)
        if ms == "MS2":
            ms2_total += amt
        else:
            ms1_total += amt
    return round(ms1_total, 4), round(ms2_total, 4)


def before_sales_invoice_submit(doc, method):
    """Validate invoice line items against PO Dispatch milestone amounts before submit.

    For each item with a POID set:
    - Validates that item.amount matches the milestone amount on PO Dispatch
      (within SAR 0.01 tolerance).
    - Validates that the cumulative invoiced amount (existing submitted invoices
      + this invoice) does not exceed the milestone amount.
    """
    for item in doc.items:
        pd_name = (item.get("poid") or "").strip()
        if not pd_name:
            continue
        if not frappe.db.exists("PO Dispatch", pd_name):
            frappe.throw(
                f"Row {item.idx}, item {item.item_code or '-'}: "
                f"PO Dispatch '{pd_name}' does not exist."
            )

        pd = frappe.db.get_value(
            "PO Dispatch", pd_name,
            ["ms1_amount", "ms2_amount", "ms1_invoiced", "ms2_invoiced", "poid"],
            as_dict=True,
        )
        if not pd:
            continue

        # Report the real POID (e.g. 1011HG3692386-98-1-1), not the PO Dispatch
        # document name (SYS-2026-75285) — the latter means nothing to PIC — and
        # lead with the invoice row number so the offending line is findable in
        # a multi-line invoice.
        poid_label = (pd.get("poid") or "").strip() or pd_name
        row_label = f"Row {item.idx}"

        item_amount = flt(item.amount or 0)
        milestone = (item.get("milestone") or "").strip().upper()
        ms1_amt = flt(pd.ms1_amount or 0)
        ms2_amt = flt(pd.ms2_amount or 0)

        if not milestone:
            # Auto-detect milestone by amount match (legacy path)
            if ms1_amt > 0 and abs(item_amount - ms1_amt) < 0.01:
                milestone = "MS1"
            elif ms2_amt > 0 and abs(item_amount - ms2_amt) < 0.01:
                milestone = "MS2"
            else:
                # Can't determine milestone — skip validation (may be a non-INET line)
                continue

        target_amt = ms1_amt if milestone == "MS1" else ms2_amt
        if target_amt <= 0:
            frappe.throw(
                f"{row_label}, item {item.item_code or '-'}: "
                f"POID '{poid_label}' has no {milestone} amount set."
            )

        # What has already been invoiced on this milestone, from BOTH records of
        # it — whichever says more.
        #
        # `_calc_invoiced_from_submitted` counts submitted Sales Invoices, which
        # is the only source this check used to have. On this deployment that is
        # almost never the whole picture: invoicing is overwhelmingly recorded by
        # moving PIC status, which stamps `ms{1,2}_invoiced` without ever raising
        # a Sales Invoice — measured, 14,748 lines of 20,439 are in that state.
        #
        # Reading only the Sales Invoices made `already` 0 on such a line, so the
        # balance branch below never engaged and the only amount accepted was the
        # whole milestone. A line confirmed short, topped up later and billed in
        # two parts could not be invoiced at all: 14 lines, SAR 5,320 of balance,
        # were stuck behind exactly this — the report was "invoice amount 63.00
        # should be 189.00" on a line already carrying 126.00.
        #
        # Taking the larger of the two can only ever tighten the cumulative
        # ceiling further down, never loosen it, so this cannot let anyone
        # over-bill a milestone.
        ms1_already, ms2_already = _calc_invoiced_from_submitted(pd_name, excluding_invoice=doc.name)
        from_invoices = ms1_already if milestone == "MS1" else ms2_already
        on_the_line = flt(pd.ms1_invoiced if milestone == "MS1" else pd.ms2_invoiced)
        already = max(flt(from_invoices), on_the_line)
        outstanding = round(target_amt - already, 2)

        # The amount must be the whole milestone, or exactly what is left of it.
        # It used to have to equal the milestone outright, which was the same
        # rule while a milestone could only be invoiced once — but a line
        # confirmed short and later topped up is billed in two parts, and the
        # second part is the balance, not the total. Anything else is still
        # refused: a typo cannot slip through as "some amount under the cap",
        # and the cumulative check below still holds the ceiling.
        if abs(item_amount - target_amt) > 0.01 and abs(item_amount - outstanding) > 0.01:
            expected = (
                f"{target_amt:,.2f}" if already <= 0.01
                else f"{outstanding:,.2f} (the balance of {target_amt:,.2f}, "
                     f"{already:,.2f} already invoiced)"
            )
            frappe.throw(
                f"{row_label}, item {item.item_code or '-'} "
                f"(POID {poid_label}, {milestone}): invoice amount {item_amount:,.2f} "
                f"should be {expected}."
            )
        if already + item_amount > target_amt + 0.01:
            frappe.throw(
                f"{row_label}, item {item.item_code or '-'} "
                f"(POID {poid_label}, {milestone}): cumulative invoiced amount "
                f"({already:,.2f} + {item_amount:,.2f} = {already + item_amount:,.2f}) "
                f"exceeds {milestone} amount {target_amt:,.2f} on PO Dispatch."
            )


def on_sales_invoice_submit(doc, method):
    """When a Sales Invoice is submitted, update PIC status to 'Commercial Invoice Submitted'.

    Reads the `poid` accounting-dimension field from each item row to find the
    PO Dispatch and updates the appropriate MS1/MS2 status.  Non-matching POIDs
    are silently skipped — the invoice may contain non-INET lines.

    Also recomputes ms1_unbilled / ms2_unbilled / remaining_milestone_pct so
    the PIC dashboards immediately reflect the new invoiced amounts.
    """
    for item in doc.items:
        pd_name = (item.get("poid") or "").strip()
        if not pd_name or not frappe.db.exists("PO Dispatch", pd_name):
            continue

        try:
            pd = frappe.db.get_value("PO Dispatch", pd_name, [
                "pic_status", "pic_status_ms2",
                "ms1_amount", "ms2_amount",
                "ms1_invoiced", "ms2_invoiced",
                "line_amount", "dispatch_status",
            ], as_dict=True)
        except Exception:
            continue
        if not pd:
            continue

        item_amount = flt(item.amount or 0)
        item_milestone = (item.get("milestone") or "").strip().upper()
        updates = {}

        ms1_amt = flt(pd.ms1_amount or 0)
        ms2_amt = flt(pd.ms2_amount or 0)

        ms1_ready = (pd.pic_status or "").strip() == "Ready for Invoice"
        ms2_ready = (pd.pic_status_ms2 or "").strip() == "Ready for Invoice"

        # Prefer the milestone tag stored on the item, fall back to amount matching
        if item_milestone in ("MS1", "MS2"):
            update_ms1 = item_milestone == "MS1" and ms1_ready
            update_ms2 = item_milestone == "MS2" and ms2_ready
        else:
            ms1_amount_match = ms1_amt > 0 and abs(item_amount - ms1_amt) < 0.01
            ms2_amount_match = ms2_amt > 0 and abs(item_amount - ms2_amt) < 0.01
            update_ms1 = ms1_ready and ms1_amount_match
            update_ms2 = ms2_ready and ms2_amount_match

        if update_ms1:
            # Accumulate from all submitted invoices for this POID
            ms1_total, _ = _calc_invoiced_from_submitted(pd_name)
            updates.update({
                "pic_status": "Commercial Invoice Submitted",
                "ms1_invoiced": ms1_total,
                "ms1_unbilled": round(ms1_amt - ms1_total, 4),
                "ms1_invoice_month": doc.posting_date,
            })

        if update_ms2:
            _, ms2_total = _calc_invoiced_from_submitted(pd_name)
            updates.update({
                "pic_status_ms2": "Commercial Invoice Submitted",
                "ms2_invoiced": ms2_total,
                "ms2_unbilled": round(ms2_amt - ms2_total, 4),
                "ms2_invoice_month": doc.posting_date,
            })

        if not updates:
            continue

        # Recompute remaining_milestone_pct from the updated invoiced values
        m1_inv = flt(updates.get("ms1_invoiced", flt(pd.ms1_invoiced or 0)))
        m2_inv = flt(updates.get("ms2_invoiced", flt(pd.ms2_invoiced or 0)))
        line = billable_amount_for(pd)
        remaining = (ms1_amt - m1_inv) + (ms2_amt - m2_inv)
        updates["remaining_milestone_pct"] = round(remaining / line * 100.0, 2) if line else 0.0

        # Same recompute update_pic_row does on a manual PIC edit — without
        # this, dispatch_status silently drifts from pic_status on every
        # invoice submission (it was previously only recomputed on a manual
        # PIC UI edit, never on the actual invoicing trigger).
        eff_ms1 = updates.get("pic_status", pd.pic_status)
        eff_ms2 = updates.get("pic_status_ms2", pd.pic_status_ms2)
        new_dispatch_status = _compute_dispatch_status_from_pic(eff_ms1, eff_ms2, ms2_amt, pd.dispatch_status)
        if new_dispatch_status:
            updates["dispatch_status"] = new_dispatch_status

        frappe.db.set_value("PO Dispatch", pd_name, updates, update_modified=True)

        # Sync Work Done billing_status to Invoiced
        wd_names = frappe.db.get_all("Work Done", {"system_id": pd_name}, pluck="name")
        for wd_name in wd_names:
            frappe.db.set_value("Work Done", wd_name, "billing_status", "Invoiced")

    _notify_role(ADMIN_NOTIFY_ROLES,
        f"[INFO] Sales Invoice {doc.name} submitted",
        "Sales Invoice", doc.name)


def on_sales_invoice_cancel(doc, method):
    """When a Sales Invoice is cancelled, recalculate invoiced amounts from remaining
    submitted invoices and revert PIC status to 'Ready for Invoice' if none remain."""
    for item in doc.items:
        pd_name = (item.get("poid") or "").strip()
        if not pd_name or not frappe.db.exists("PO Dispatch", pd_name):
            continue

        try:
            pd = frappe.db.get_value("PO Dispatch", pd_name, [
                "pic_status", "pic_status_ms2",
                "ms1_amount", "ms2_amount",
                "line_amount", "dispatch_status",
            ], as_dict=True)
        except Exception:
            continue
        if not pd:
            continue

        item_milestone = (item.get("milestone") or "").strip().upper()
        updates = {}

        ms1_amt = flt(pd.ms1_amount or 0)
        ms2_amt = flt(pd.ms2_amount or 0)

        ms1_submitted = (pd.pic_status or "").strip() == "Commercial Invoice Submitted"
        ms2_submitted = (pd.pic_status_ms2 or "").strip() == "Commercial Invoice Submitted"

        revert_ms1 = (item_milestone == "MS1" and ms1_submitted) or (not item_milestone and ms1_submitted)
        revert_ms2 = (item_milestone == "MS2" and ms2_submitted) or (not item_milestone and ms2_submitted)

        if revert_ms1:
            # Recalculate from remaining submitted invoices (excluding this cancelled one)
            ms1_remaining, _ = _calc_invoiced_from_submitted(pd_name, excluding_invoice=doc.name)
            if ms1_remaining > 0:
                updates.update({
                    "ms1_invoiced": ms1_remaining,
                    "ms1_unbilled": round(ms1_amt - ms1_remaining, 4),
                })
            else:
                updates.update({
                    "pic_status": "Ready for Invoice",
                    "ms1_invoiced": 0,
                    "ms1_unbilled": ms1_amt,
                    "ms1_invoice_month": None,
                })

        if revert_ms2:
            _, ms2_remaining = _calc_invoiced_from_submitted(pd_name, excluding_invoice=doc.name)
            if ms2_remaining > 0:
                updates.update({
                    "ms2_invoiced": ms2_remaining,
                    "ms2_unbilled": round(ms2_amt - ms2_remaining, 4),
                })
            else:
                updates.update({
                    "pic_status_ms2": "Ready for Invoice",
                    "ms2_invoiced": 0,
                    "ms2_unbilled": ms2_amt,
                    "ms2_invoice_month": None,
                })

        if not updates:
            continue

        m1_inv = flt(updates.get("ms1_invoiced", 0))
        m2_inv = flt(updates.get("ms2_invoiced", 0))
        line = billable_amount_for(pd) or (ms1_amt + ms2_amt)
        remaining = (ms1_amt - m1_inv) + (ms2_amt - m2_inv)
        updates["remaining_milestone_pct"] = round(remaining / line * 100.0, 2) if line else 0.0

        eff_ms1 = updates.get("pic_status", pd.pic_status)
        eff_ms2 = updates.get("pic_status_ms2", pd.pic_status_ms2)
        new_dispatch_status = _compute_dispatch_status_from_pic(eff_ms1, eff_ms2, ms2_amt, pd.dispatch_status)
        if new_dispatch_status:
            updates["dispatch_status"] = new_dispatch_status

        frappe.db.set_value("PO Dispatch", pd_name, updates, update_modified=True)

        # Revert Work Done billing_status only if no submitted invoices remain for this POID
        ms1_rem, ms2_rem = _calc_invoiced_from_submitted(pd_name, excluding_invoice=doc.name)
        if ms1_rem + ms2_rem <= 0:
            wd_names = frappe.db.get_all("Work Done", {"system_id": pd_name}, pluck="name")
            for wd_name in wd_names:
                frappe.db.set_value("Work Done", wd_name, "billing_status", "")

    _notify_role("INET PIC",
        f"[ALERT] Sales Invoice {doc.name} was cancelled — dispatches reverted",
        "Sales Invoice", doc.name)


def _po_dispatch_names_from_payment_entry(pe_doc):
    """Return list of (pd_name, milestone, si_name) tuples from a Payment Entry.

    Walks the references child table for Sales Invoice entries, then reads
    each SI's item rows to find POID accounting dimensions.
    """
    results = []
    for ref in (pe_doc.get("references") or []):
        if (ref.get("reference_doctype") or "") != "Sales Invoice":
            continue
        si_name = (ref.get("reference_name") or "").strip()
        if not si_name:
            continue
        try:
            si_items = frappe.db.get_all(
                "Sales Invoice Item",
                filters={"parent": si_name},
                fields=["poid", "milestone", "amount"],
            )
        except Exception:
            continue
        for item in si_items:
            pd_name = (item.get("poid") or "").strip()
            if pd_name and frappe.db.exists("PO Dispatch", pd_name):
                results.append({
                    "pd_name": pd_name,
                    "milestone": (item.get("milestone") or "").strip().upper(),
                    "si_name": si_name,
                    "amount": flt(item.get("amount") or 0),
                })
    return results


def on_payment_entry_submit(doc, method=None):
    """When a Payment Entry is submitted for a Sales Invoice that has POID items,
    advance pic_status / pic_status_ms2 from 'Commercial Invoice Submitted'
    to 'Commercial Invoice Closed' and stamp the payment received date.
    """
    posting_date = doc.posting_date
    seen = set()
    for entry in _po_dispatch_names_from_payment_entry(doc):
        pd_name = entry["pd_name"]
        milestone = entry["milestone"]
        key = (pd_name, milestone)
        if key in seen:
            continue
        seen.add(key)

        try:
            pd = frappe.db.get_value("PO Dispatch", pd_name, [
                "pic_status", "pic_status_ms2",
                "ms1_amount", "ms2_amount", "dispatch_status",
            ], as_dict=True)
        except Exception:
            continue
        if not pd:
            continue

        ms1_status = (pd.pic_status or "").strip()
        ms2_status = (pd.pic_status_ms2 or "").strip()
        ms1_amt = flt(pd.ms1_amount or 0)
        ms2_amt = flt(pd.ms2_amount or 0)
        updates = {}

        # Determine which milestone to close
        if milestone == "MS1":
            close_ms1 = ms1_status == "Commercial Invoice Submitted"
            close_ms2 = False
        elif milestone == "MS2":
            close_ms1 = False
            close_ms2 = ms2_status == "Commercial Invoice Submitted"
        else:
            # No milestone tag — fall back to amount matching
            amt = entry["amount"]
            close_ms1 = ms1_status == "Commercial Invoice Submitted" and ms1_amt > 0 and abs(amt - ms1_amt) < 0.01
            close_ms2 = ms2_status == "Commercial Invoice Submitted" and ms2_amt > 0 and abs(amt - ms2_amt) < 0.01

        if close_ms1:
            updates["pic_status"] = "Commercial Invoice Closed"
            updates["ms1_payment_received_date"] = posting_date
        if close_ms2:
            updates["pic_status_ms2"] = "Commercial Invoice Closed"
            updates["ms2_payment_received_date"] = posting_date

        if updates:
            eff_ms1 = updates.get("pic_status", ms1_status)
            eff_ms2 = updates.get("pic_status_ms2", ms2_status)
            new_dispatch_status = _compute_dispatch_status_from_pic(eff_ms1, eff_ms2, ms2_amt, pd.dispatch_status)
            if new_dispatch_status:
                updates["dispatch_status"] = new_dispatch_status
            frappe.db.set_value("PO Dispatch", pd_name, updates, update_modified=True)


def on_payment_entry_cancel(doc, method=None):
    """When a Payment Entry is cancelled, revert pic_status from
    'Commercial Invoice Closed' back to 'Commercial Invoice Submitted'
    and clear the payment received date.
    """
    seen = set()
    for entry in _po_dispatch_names_from_payment_entry(doc):
        pd_name = entry["pd_name"]
        milestone = entry["milestone"]
        key = (pd_name, milestone)
        if key in seen:
            continue
        seen.add(key)

        try:
            pd = frappe.db.get_value("PO Dispatch", pd_name, [
                "pic_status", "pic_status_ms2", "ms2_amount", "dispatch_status",
            ], as_dict=True)
        except Exception:
            continue
        if not pd:
            continue

        ms1_status = (pd.pic_status or "").strip()
        ms2_status = (pd.pic_status_ms2 or "").strip()
        updates = {}

        if milestone == "MS1":
            revert_ms1 = ms1_status == "Commercial Invoice Closed"
            revert_ms2 = False
        elif milestone == "MS2":
            revert_ms1 = False
            revert_ms2 = ms2_status == "Commercial Invoice Closed"
        else:
            revert_ms1 = ms1_status == "Commercial Invoice Closed"
            revert_ms2 = ms2_status == "Commercial Invoice Closed"

        if revert_ms1:
            updates["pic_status"] = "Commercial Invoice Submitted"
            updates["ms1_payment_received_date"] = None
        if revert_ms2:
            updates["pic_status_ms2"] = "Commercial Invoice Submitted"
            updates["ms2_payment_received_date"] = None

        if updates:
            eff_ms1 = updates.get("pic_status", ms1_status)
            eff_ms2 = updates.get("pic_status_ms2", ms2_status)
            new_dispatch_status = _compute_dispatch_status_from_pic(eff_ms1, eff_ms2, pd.ms2_amount, pd.dispatch_status)
            if new_dispatch_status:
                updates["dispatch_status"] = new_dispatch_status
            frappe.db.set_value("PO Dispatch", pd_name, updates, update_modified=True)


@frappe.whitelist()
def get_work_done_attachments_for_dispatch(po_dispatch):
    """Return Frappe File attachments from all Work Done docs for a PO Dispatch."""
    po_dispatch = (po_dispatch or "").strip()
    if not po_dispatch:
        return []
    wd_names = frappe.db.get_all("Work Done", {"system_id": po_dispatch}, pluck="name")
    if not wd_names:
        return []
    return frappe.db.get_all(
        "File",
        filters={"attached_to_doctype": "Work Done", "attached_to_name": ["in", wd_names]},
        fields=["name", "file_name", "file_url", "file_size", "is_private", "creation"],
        order_by="creation asc",
    )


# A milestone that's already been invoiced can't be rejected — the other
# milestone on the same line is independent and may still be rejectable.
_REJECT_BLOCKED_STATUSES = {"Commercial Invoice Submitted", "Commercial Invoice Closed"}

@frappe.whitelist()
def reject_pic_line(po_dispatches, milestone="MS1", remark=None, im=None, new_status=None):
    """PIC rejects one or more lines for a given milestone.

    ``new_status`` is required and explicit — the PIC picks it (the frontend
    pre-fills the line's current status as a starting point, but nothing is
    auto-computed server-side). Can be any real pic_status option except
    the two invoiced ones (a reject can't manufacture an invoiced state).

    Marks a Work Done record 'PIC Rejected' so the IM sees it on their Work
    Done page and can resubmit — if no confirmed Work Done exists for this
    line (legacy/archive lines with no real execution history), one is
    created on the spot rather than silently doing nothing. Blocked once
    the target milestone has actually been invoiced (Commercial Invoice
    Submitted/Closed); the other milestone on the same line can still be
    rejected independently.

    ``im`` is only used to backfill PO Dispatch.im when a line has none —
    required in that case so there's someone to notify.
    """
    _pic_role_or_throw()
    new_status = (new_status or "").strip()
    if not new_status:
        frappe.throw("new_status is required")
    valid_statuses = [
        o for o in (frappe.get_meta("PO Dispatch").get_field("pic_status").options or "").split("\n")
        if o.strip()
    ]
    if new_status not in valid_statuses:
        frappe.throw(f"Invalid new_status: {new_status}")
    if new_status in _REJECT_BLOCKED_STATUSES:
        frappe.throw(f"Can't set the resulting status to {new_status} via reject.")
    if isinstance(po_dispatches, str):
        try:
            parsed = frappe.parse_json(po_dispatches)
            if isinstance(parsed, (list, tuple)):
                po_dispatches = parsed
        except Exception:
            po_dispatches = [po_dispatches]
    if not isinstance(po_dispatches, (list, tuple)) or not po_dispatches:
        frappe.throw("po_dispatches list is required")

    remark = (remark or "").strip()
    if not remark:
        frappe.throw("Rejection remark is required")

    milestone = str(milestone or "MS1").upper()
    if milestone == "MS2":
        status_field = "pic_status_ms2"
        closed_flag = "ms2_closed"
        # MS2 has no dedicated rejection-remark field like MS1's
        # pic_rejection_remark — reuse its general-purpose detail remark.
        remark_field = "pic_detail_remark_ms2"
    else:
        status_field = "pic_status"
        closed_flag = "ms1_closed"
        remark_field = "pic_rejection_remark"

    im = (im or "").strip() or None
    if im and not frappe.db.exists("IM Master", im):
        frappe.throw(f"Invalid IM: {im}")

    updated = []
    errors = []
    for name in po_dispatches:
        name = str(name or "").strip()
        if not name:
            continue
        if not frappe.db.exists("PO Dispatch", name):
            errors.append({"po_dispatch": name, "error": "Not found"})
            continue

        pd = frappe.db.get_value("PO Dispatch", name, ["im", "poid", status_field], as_dict=True)
        label = pd.get("poid") or name
        current_status = (pd.get(status_field) or "").strip()
        if current_status in _REJECT_BLOCKED_STATUSES:
            errors.append({
                "po_dispatch": name,
                "error": f"{label}: {milestone} is already {current_status} — can't reject an invoiced milestone.",
            })
            continue

        if not pd.get("im"):
            if not im:
                errors.append({"po_dispatch": name, "error": f"{label}: No IM assigned — pick an IM to notify before rejecting."})
                continue
            frappe.db.set_value("PO Dispatch", name, "im", im, update_modified=False)

        _apply_pic_rejection_to_work_done(name, closed_flag)

        frappe.db.set_value("PO Dispatch", name, status_field, new_status, update_modified=True)
        if frappe.db.has_column("PO Dispatch", remark_field):
            frappe.db.set_value("PO Dispatch", name, remark_field, remark, update_modified=False)
        updated.append({"po_dispatch": name, status_field: new_status})

    if updated:
        frappe.db.commit()
        try:
            from inet_app.api.notifications import notify_im_pic_rejected
            for u in updated:
                notify_im_pic_rejected(u["po_dispatch"])
        except Exception:
            pass

    return {
        "updated": updated,
        "errors": errors,
        "summary": {
            "total": len(po_dispatches),
            "updated_count": len(updated),
            "error_count": len(errors),
        },
    }


@frappe.whitelist()
def get_po_dispatch_im_attachments(po_dispatch):
    """Return IM file attachments for a PO Dispatch (uploaded by IM).
    Includes legacy im_attachment and the newer im_doc1/im_doc2 slots."""
    po_dispatch = (po_dispatch or "").strip()
    if not po_dispatch:
        return []
    return frappe.db.sql(
        """
        SELECT name, file_name, file_url, file_size, attached_to_field, creation
        FROM `tabFile`
        WHERE attached_to_doctype = 'PO Dispatch'
          AND attached_to_name = %s
          AND attached_to_field IN ('im_attachment', 'im_doc1', 'im_doc2', 'im_doc2a', 'im_doc2b', 'im_doc2c')
        ORDER BY attached_to_field, creation ASC
        """,
        po_dispatch,
        as_dict=True,
    )


@frappe.whitelist()
def get_po_dispatch_pic_attachments(po_dispatch):
    """Return PIC file attachments for a PO Dispatch (uploaded by PIC)."""
    _pic_role_or_throw()
    po_dispatch = (po_dispatch or "").strip()
    if not po_dispatch:
        return []
    return frappe.get_all(
        "File",
        filters={
            "attached_to_doctype": "PO Dispatch",
            "attached_to_name": po_dispatch,
            "attached_to_field": "pic_attachment",
        },
        fields=["name", "file_name", "file_url", "file_size", "creation"],
        order_by="creation desc",
    )


@frappe.whitelist()
def get_line_lifecycle(po_dispatch=None):
    """One line, end to end, for a detail popup: confirmation, Work Done,
    customer billing per milestone and the supplier side per milestone.

    Every figure is read from where its own page reads it — invoice numbers
    through the Invoice Detail SQL, the split through attach_allocations — so
    the popup cannot disagree with the page a user checks it against.
    """
    _pic_role_or_throw()
    name = (po_dispatch or "").strip()
    if not name or not frappe.db.exists("PO Dispatch", name):
        frappe.throw("Unknown line")

    want = ["name", "poid", "qty", "rate", "line_amount", "dispatch_status", "contract",
            "confirmed_qty", "confirmed_amount", "remaining_qty", "remaining_qty_action",
            "confirmation_date", "confirmed_by", "im_confirmation_note", "pic_rejection_remark",
            "sqc_status", "pat_status", "isdp_owner", "ibuy_owner", "sub_po_supplier"]
    for n in ("1", "2"):
        want += [f"ms{n}_pct", f"ms{n}_amount", f"ms{n}_applied_date", f"ms{n}_invoiced",
                 f"ms{n}_unbilled", f"ms{n}_invoice_month", f"ms{n}_payment_received_date",
                 f"sub_po_status_ms{n}", f"sub_po_pct_ms{n}", f"sub_po_amount_ms{n}",
                 f"sub_po_date_ms{n}", f"sub_paid_date_ms{n}", f"sub_po_remark_ms{n}"]
    want += ["pic_status", "pic_status_ms2", "pic_detail_remark", "pic_detail_remark_ms2"]
    have = set(frappe.db.get_table_columns("PO Dispatch"))
    line = frappe.db.get_value("PO Dispatch", name, [f for f in want if f in have], as_dict=True) or {}
    if line.get("contract"):
        line["contract_model"] = frappe.db.get_value(
            "Subcontract Master", line["contract"], "contract_model")

    wd_fields = [f for f in ("name", "source", "executed_qty", "revenue_sar", "subcontractor",
                             "submission_status", "ready_for_confirmation_at", "confirmed_at",
                             "ms1_closed", "ms1_closed_at", "ms2_closed", "ms2_closed_at",
                             "direct_close_by", "creation")
                 if frappe.db.has_column("Work Done", f)]
    work_done = frappe.get_all("Work Done", filters={"system_id": name},
                               fields=wd_fields, order_by="creation asc")

    invoices = {}
    for n in (1, 2):
        rows = frappe.db.sql(_invoice_detail_milestone_sql(n, ["pd.name = %s"]), (name,), as_dict=True)
        if rows:
            invoices[f"ms{n}"] = {"invoice_no": rows[0].get("invoice_no"),
                                  "invoice_date": rows[0].get("invoice_date"),
                                  "source": rows[0].get("source")}

    from inet_app.api.subcontractor_sync import attach_allocations
    holder = [{"po_dispatch": name}]
    attach_allocations(holder, key="po_dispatch")

    return {
        "line": line,
        "work_done": work_done,
        "invoices": invoices,
        "allocations": holder[0].get("subcontract_allocations") or [],
    }
