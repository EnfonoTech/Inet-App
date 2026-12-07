import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import DataTableWrapper from "../../components/DataTableWrapper";
import PageSummary from "../../components/PageSummary";
import { usePublishedQuery } from "../../hooks/usePublishedQuery";
import TableRowsLimitFooter from "../../components/TableRowsLimitFooter";
import { useTableRowLimit, TABLE_ROW_LIMIT_ALL } from "../../context/TableRowLimitContext";
import { useDebounced } from "../../hooks/useDebounced";
import { pmApi } from "../../services/api";
import useFilterOptions from "../../hooks/useFilterOptions";
import SearchableSelect from "../../components/SearchableSelect";
import LineAttributeFilters, { useLineAttributeFilters } from "../../components/LineAttributeFilters";
import ExportExcelButton from "../../components/ExportExcelButton";
import { useAuth } from "../../context/AuthContext";
import DateRangePicker from "../../components/DateRangePicker";
import { RemainderBadge } from "../../components/ConfirmedQtyFields";
import { handleSearchPaste } from "../../utils/searchPaste";
import { copySelectedPoids } from "../../utils/selectedPoids";
import { PoStatusBadge, PicStatusBadge, PicMs2Badge, IMStatusBadge, SubcontractorCell, SubcontractorSplitTable, isPicRejection, picRejectionReasonError, picRejectionReasonKey } from "./picShared";
import { useProgressiveRows } from "../../hooks/useProgressiveRows";
import { isoLocal } from "../../utils/weeks";
import { DeductionsPanel } from "./PayoutDeduction";
import { money, qty, count as fmt } from "../../utils/numberFormat";

import { DOC_REQUIREMENTS } from "../../utils/docRequirements";
const fmtInt = new Intl.NumberFormat("en", { maximumFractionDigits: 0 });


const PIC_STATUSES = [
  "Work Not Done",
  "Under Process to Apply",
  "Under I-BUY",
  "Under ISDP",
  "I-BUY Rejected",
  "ISDP Rejected",
  "Ready for Invoice",
  "Commercial Invoice Submitted",
  "Commercial Invoice Closed",
  "PO Need to Cancel",
  "PO Line Canceled",
];

// Closed = paid. Moving a milestone into it needs the payment received date
// (the server refuses it otherwise); the form pre-fills today.
const PIC_PAID_STATUS = "Commercial Invoice Closed";

// Resulting-status choices for the Reject modal — anything except the two
// invoiced statuses (a reject can't manufacture an invoiced state).
const REJECT_STATUS_OPTIONS = PIC_STATUSES.filter(
  (s) => s !== "Commercial Invoice Submitted" && s !== "Commercial Invoice Closed"
);

function currentPicStatusFor(row, milestone) {
  if (!row) return "Work Not Done";
  if (milestone === "MS2") return row.pic_status_ms2 || "Work Not Done";
  return row.pic_status_effective || row.pic_status_stored || "Work Not Done";
}

// PO Dispatch's dispatch_status field — see po_dispatch.json.
const PO_STATUSES = [
  "Pending",
  "Dispatched",
  "Planned",
  "Backend Assigned",
  "Completed",
  "Partially Submitted",
  "Submitted",
  "Partially Closed",
  "Closed",
  "Cancelled",
];

// Columns the CSV includes — subset of the table columns the user actually
// works with day-to-day. Dynamic doctype fields added via Manage Table aren't
// included to keep the export deterministic.
const CSV_COLUMNS = [
  ["subcontractor", "Subcontract"],
  ["contract_model", "Contract Model"],
  ["poid", "POID"],
  ["po_no", "PO No"],
  ["customer", "Customer"],
  ["im_full_name", "IM"],
  ["dispatch_status", "PO Status"],
  ["project_domain", "Project Domain"],
  ["project_code", "Project"],
  ["project_name", "Project Name"],
  ["item_code", "Item Code"],
  ["item_description", "Item Description"],
  ["site_code", "DUID"],
  ["site_name", "Site Name"],
  ["qty", "Qty"],
  // Ordered and confirmed stay separate columns so a short delivery reads as
  // "3 ordered / 2 confirmed" to whoever raises the invoice, rather than the
  // reduction being invisible.
  ["confirmed_qty", "Confirmed Qty"],
  ["remaining_qty", "Remaining Qty"],
  ["remaining_qty_action", "Remaining Qty Decision"],
  ["rate", "Unit Price"],
  ["line_amount", "Line Amount"],
  ["confirmed_amount", "Confirmed Amount"],
  ["tax_rate", "Tax Rate"],
  ["payment_terms", "Payment Terms"],
  ["sqc_status", "SQC Status"],
  ["pat_status", "PAT Status"],
  ["pic_status_effective", "PIC Status (MS1)"],
  ["isdp_owner", "ISDP Owner"],
  ["ibuy_owner", "iBuy Owner"],
  ["pic_rejection_remark", "PIC Rejection Reason"],
  ["pic_detail_remark", "Detail Remarks (MS1)"],
  ["ms1_applied_date", "Applied Date (MS1)"],
  ["ms1_pct", "MS1 %"],
  ["ms1_amount", "MS1 Amount"],
  ["ms1_invoiced", "MS1 Invoiced"],
  ["ms1_vat", "MS1 VAT"],
  ["ms1_unbilled", "MS1 Unbilled"],
  ["ms1_invoice_month", "MS1 Invoicing Month"],
  // What the app means by "invoiced": the Sales Invoice's own posting date,
  // the imported month for anything billed before the portal raised invoices.
  ["ms1_invoiced_date", "MS1 Invoiced Date"],
  ["ms1_ibuy_inv_date", "MS1 IBUY/INV Date"],
  ["pic_status_ms2", "PIC Status (MS2)"],
  ["pic_detail_remark_ms2", "Detail Remarks (MS2)"],
  ["ms2_applied_date", "Applied Date (MS2)"],
  ["ms2_pct", "MS2 %"],
  ["ms2_amount", "MS2 Amount"],
  ["ms2_invoiced", "MS2 Invoiced"],
  ["ms2_vat", "MS2 VAT"],
  ["ms2_unbilled", "MS2 Unbilled"],
  ["ms2_invoice_month", "MS2 Invoicing Month"],
  ["ms2_invoiced_date", "MS2 Invoiced Date"],
  ["ms2_ibuy_inv_date", "MS2 IBUY/INV Date"],
  ["remaining_milestone_pct", "Remaining Milestone %"],
  ["linked_invoices_csv", "Linked Invoice"],
];

function downloadPicTrackerCsv(rows) {
  if (!rows || !rows.length) return;
  const esc = (v) => {
    const s = v == null ? "" : String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const header = CSV_COLUMNS.map(([, label]) => esc(label)).join(",");
  const lines = [header];
  rows.forEach((r) => {
    lines.push(CSV_COLUMNS.map(([k]) => {
      let v = r[k];
      // Dates often arrive as full ISO with time; trim to YYYY-MM-DD for spreadsheet friendliness.
      if (v && /_date$|_month$/.test(k)) v = String(v).slice(0, 10);
      return esc(v);
    }).join(","));
  });
  const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `pic-tracker-${new Date().toISOString().slice(0, 10)}.csv`;
  a.click();
  URL.revokeObjectURL(a.href);
}

export default function PICTracker() {
  const { role } = useAuth();
  const navigate = useNavigate();
  const { rowLimit } = useTableRowLimit();
  const [rows, setRows] = useState([]);
  const [totalCount, setTotalCount] = useState(0);
  // True MS1/MS2 sums across every row matching the current filters — from
  // the backend, independent of the row-limit cap. Distinct from the
  // `totals` useMemo below, which sums only the currently loaded rows for
  // the table's own footer (a spreadsheet-style "sum of what's visible").
  const [aggTotals, setAggTotals] = useState({ ms1_amount: 0, ms1_invoiced: 0, ms1_vat: 0, ms2_amount: 0, ms2_invoiced: 0, ms2_vat: 0 });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [selected, setSelected] = useState(new Set());
  const [toastMsg, setToastMsg] = useState(null);
  const [copyErr, setCopyErr] = useState(null);

  // Create Sales Invoice modal state (operates on current selection)
  const [showInvoiceModal, setShowInvoiceModal] = useState(false);
  const [invoiceBusy, setInvoiceBusy] = useState(false);
  const [invoiceResult, setInvoiceResult] = useState(null);

  // Reject modal state (operates on current selection)
  const [showReject, setShowReject] = useState(false);
  const [rejectRemark, setRejectRemark] = useState("");
  const [rejectMilestone, setRejectMilestone] = useState("MS1");
  // "" = let the server pick the default (Work Not Done / I-BUY Rejected /
  // ISDP Rejected, based on the line's current status).
  const [rejectNewStatus, setRejectNewStatus] = useState("");
  const [rejectBusy, setRejectBusy] = useState(false);
  const [rejectErr, setRejectErr] = useState(null);
  // Lines the last reject attempt reported as missing an IM — surfaces an
  // inline IM picker so the reject can be retried once one's chosen,
  // instead of silently failing for legacy lines with no IM assigned.
  const [rejectNeedsIm, setRejectNeedsIm] = useState([]);
  const [rejectImOptions, setRejectImOptions] = useState([]);
  const [rejectImPick, setRejectImPick] = useState("");

  const [search, setSearch] = useState("");
  const searchDebounced = useDebounced(search, 300);

  // ── Manage Table column filters ──────────────────────────────────────
  // Each column's typed value is matched only against that column's own
  // value on the backend (see column_filters / col_filter_map in
  // list_pic_rows), not blended into the top search box's wide
  // multi-column search.
  const [columnFilters, setColumnFilters] = useState({});
  useEffect(() => {
    const onFiltersChanged = (e) => {
      if (e.detail?.tableKey !== "pic-tracker-v2") return;
      setColumnFilters(e.detail.filters || {});
    };
    document.addEventListener("tablepro:filters-changed", onFiltersChanged);
    return () => document.removeEventListener("tablepro:filters-changed", onFiltersChanged);
  }, []);
  // Excel column-filter dropdowns cascade off exactly the query the rows
  // were fetched with (recorded by the fetch effect below).
  // Published for the header summary — see usePublishedQuery.
  const [summaryQuery, publishSummaryQuery] = usePublishedQuery();
  const queryArgsRef = useRef({});
  useEffect(() => {
    const onRequestOptions = (e) => {
      if (e.detail?.tableKey !== "pic-tracker-v2") return;
      e.detail.respond(pmApi.getColumnFilterOptions({
        source: "pic_rows",
        col_key: e.detail.colKey,
        bucket: e.detail.bucket,
        search: e.detail.search,
        limit: e.detail.limit,
        portal_filters: queryArgsRef.current,
        extra: { stage: "active" },
        exclude_column: e.detail.colKey,
      }));
    };
    document.addEventListener("tablepro:request-column-options", onRequestOptions);
    return () => document.removeEventListener("tablepro:request-column-options", onRequestOptions);
  }, []);

  // Either a legacy substring string or the Excel-style { values, blanks,
  // contains } object. String(obj) is "[object Object]" — always truthy — so
  // an emptied Excel selection would never clear without this.
  const activeColumnFilters = Object.fromEntries(
    Object.entries(columnFilters).filter(([, v]) => (
      v && typeof v === "object"
        ? (Array.isArray(v.values) && v.values.some((x) => String(x ?? "").trim()))
          || !!v.blanks || !!String(v.contains || "").trim()
        : String(v || "").trim()
    ))
  );
  const columnFiltersKey = JSON.stringify(activeColumnFilters);
  const columnFiltersDebounced = useDebounced(columnFiltersKey, 300);

  const [picFilter, setPicFilter] = useState(() => {
    const v = new URLSearchParams(window.location.search).get("pic_status");
    return v ? [v] : [];
  });
  const [picMs2Filter, setPicMs2Filter] = useState(() => {
    const v = new URLSearchParams(window.location.search).get("pic_ms2_status");
    return v ? [v] : [];
  });
  const [projectFilter, setProjectFilter] = useState([]);
  const [duidFilter, setDuidFilter] = useState([]);
  const [poStatusFilter, setPoStatusFilter] = useState([]);
  const [dateRange, setDateRange] = useState({ from: "", to: "" });
  const [subconFilter, setSubconFilter] = useState([]);
  const attr = useLineAttributeFilters({ withSubcontractor: false });
  const [isdpOwnerFilter, setIsdpOwnerFilter] = useState([]);
  const [ibuyOwnerFilter, setIbuyOwnerFilter] = useState([]);

  // Per-row edit popover
  const [editFor, setEditFor] = useState(null);
  const [editFields, setEditFields] = useState({});
  const [editBusy, setEditBusy] = useState(false);
  const [editErr, setEditErr] = useState(null);

  // Bulk action modal
  const [showBulk, setShowBulk] = useState(false);
  const [bulkMilestone, setBulkMilestone] = useState("MS1");
  const [bulkStatus, setBulkStatus] = useState("Under Process to Apply");
  const [bulkRemark, setBulkRemark] = useState("");
  const [bulkAppliedDate, setBulkAppliedDate] = useState("");
  const [bulkReceivedDate, setBulkReceivedDate] = useState(() => isoLocal(new Date()));
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkErr, setBulkErr] = useState(null);

  // refreshKey bumps fire a manual reload (Refresh button) without changing
  // any filter state. The single useEffect below is the only place that
  // fetches; its cancellation guard prevents a slow earlier fetch from
  // overwriting a fast newer one when the user changes the row limit.
  const [refreshKey, setRefreshKey] = useState(0);
  const load = useCallback(() => setRefreshKey((k) => k + 1), []);

  // Remembers what the LAST real server fetch actually returned, and under
  // what limit + filters. Shrinking the row limit (e.g. All -> 20, or
  // 2500 -> 20) never needs another round-trip — whatever's being asked for
  // is already sitting in memory from the larger fetch; just show fewer of
  // the same rows. Only growing the limit (needing rows that were never
  // fetched at all) — or any OTHER filter actually changing — hits the
  // server. `signature` covers everything the fetch depends on except the
  // row limit itself, so a limit-only shrink is the only thing this skips.
  const lastFetchRef = useRef({ signature: null, limit: null, rows: [] });

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const portal = {};
      if (searchDebounced.trim()) portal.search = searchDebounced.trim();
      if (picFilter.length) portal.pic_status = picFilter;
      if (picMs2Filter.length) portal.pic_status_ms2 = picMs2Filter;
      if (projectFilter.length) portal.project_code = projectFilter;
      if (duidFilter.length) portal.site_code = duidFilter;
      if (poStatusFilter.length) portal.dispatch_status = poStatusFilter;
      if (dateRange.from) portal.from_date = dateRange.from;
      if (dateRange.to) portal.to_date = dateRange.to;
      if (subconFilter.length) portal.subcontractor = subconFilter;
      attr.apply(portal);
      if (isdpOwnerFilter.length) portal.isdp_owner = isdpOwnerFilter;
      if (ibuyOwnerFilter.length) portal.ibuy_owner = ibuyOwnerFilter;
      const colFilters = JSON.parse(columnFiltersDebounced);
      if (Object.keys(colFilters).length) portal.column_filters = colFilters;
      const signature = JSON.stringify([portal, refreshKey]);

      const prev = lastFetchRef.current;
      const alreadyHaveEnough = prev.signature === signature && (
        prev.limit === TABLE_ROW_LIMIT_ALL
        || (rowLimit !== TABLE_ROW_LIMIT_ALL && rowLimit <= prev.limit)
      );
      if (alreadyHaveEnough) {
        // Deliberately NOT calling setRows() here — leave `rows` (and
        // whatever's already mounted in the DOM) exactly as-is. Slicing it
        // down would still force React to unmount however many rows that
        // drops, which is real, unavoidable DOM-teardown cost regardless of
        // how cheaply React's own diffing decides to do it. Instead the
        // render below just hides anything beyond the new limit via CSS —
        // a style change on already-existing rows, not a removal, so
        // DataTablePro's mutation watcher (childList only) doesn't even see
        // it. total_count/totals are server-computed aggregates over the
        // whole filtered set, independent of the row limit — still correct.
        return;
      }

      setLoading(true);
      setError(null);
      try {
        queryArgsRef.current = portal;
        publishSummaryQuery(portal);
        const res = await pmApi.listPicRows("active", portal, rowLimit);
        if (cancelled) return;
        const fetchedRows = Array.isArray(res?.rows) ? res.rows : [];
        setRows(fetchedRows);
        setTotalCount(Number(res?.total_count) || 0);
        setAggTotals({
          ms1_amount: Number(res?.totals?.ms1_amount) || 0,
          ms1_invoiced: Number(res?.totals?.ms1_invoiced) || 0,
          ms1_vat: Number(res?.totals?.ms1_vat) || 0,
          ms2_amount: Number(res?.totals?.ms2_amount) || 0,
          ms2_invoiced: Number(res?.totals?.ms2_invoiced) || 0,
          ms2_vat: Number(res?.totals?.ms2_vat) || 0,
        });
        setSelected(new Set());
        lastFetchRef.current = { signature, limit: rowLimit, rows: fetchedRows };
      } catch (err) {
        if (cancelled) return;
        setError(err.message || "Failed to load PIC rows");
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchDebounced, picFilter, picMs2Filter, projectFilter, duidFilter, poStatusFilter, dateRange, subconFilter, attr.key, isdpOwnerFilter, ibuyOwnerFilter, rowLimit, refreshKey, columnFiltersDebounced]);

  // Tried true row virtualization here (@tanstack/react-virtual) to also
  // fix scroll-time paint lag on top of the freeze fix below — reverted:
  // DataTablePro's MutationObserver reprocesses the whole table on every
  // tbody child-list change, and the virtualizer swaps rows in/out on every
  // scroll tick, so the two fought each other and the table stopped
  // rendering rows entirely. See useProgressiveRows — mounts large row sets
  // in chunks so the browser doesn't show "Page Unresponsive" on tables with
  // "All" rows loaded (19k+ on PIC Tracker / PO Dispatch). "All" still means
  // every row; only how fast it lands in the DOM changes. Scrolling through
  // a fully-mounted 19k-row table can still show brief paint lag since every
  // row stays in the DOM — a real but much smaller remaining limitation.
  // mounting: true while rows are still being chunked into the DOM, even
  // after the fetch itself (loading) has already resolved — a big "All"
  // table takes several more seconds to finish mounting past that point,
  // and without this the loading overlay disappears looking "done" while
  // scrolling still reveals blank, not-yet-mounted rows underneath.
  const [mounting, setMounting] = useState(false);
  const tableScrollRef = useRef(null);
  const visibleRows = useProgressiveRows(rows, { paused: loading, onMountingChange: setMounting, scrollRef: tableScrollRef, chunk: 400 });
  // How many of `visibleRows` to actually show — anything beyond this is
  // hidden via CSS in the render below rather than removed from `rows`.
  // `rows` itself may hold MORE than this (see the skip-fetch logic above:
  // shrinking the limit after "All" already loaded everything doesn't trim
  // `rows`, since slicing it would still force React to tear down however
  // many rows that drops — real DOM-removal cost regardless of how the
  // diffing gets there). Hiding via style instead is a plain attribute
  // update on rows that already exist, so it's cheap AND doesn't trigger
  // DataTablePro's mutation watcher (childList only, not attributes).
  const displayLimit = rowLimit === TABLE_ROW_LIMIT_ALL ? Infinity : rowLimit;
  const displayedCount = Math.min(rows.length, displayLimit);

  const { options: dispOpts } = useFilterOptions("PO Dispatch", ["project_code", "site_code", "isdp_owner", "ibuy_owner", "contract"]);
  const projectOptions = dispOpts.project_code || [];
  const duidOptions = dispOpts.site_code || [];
  const subconOptions = (dispOpts.contract || []).filter(Boolean).map((v) => ({ id: v, label: v }));
  const isdpOwnerOptions = (dispOpts.isdp_owner || []).filter(Boolean).map((v) => ({ id: v, label: v }));
  const ibuyOwnerOptions = (dispOpts.ibuy_owner || []).filter(Boolean).map((v) => ({ id: v, label: v }));

  const hasFilters = !!(search || picFilter.length || picMs2Filter.length || projectFilter.length || duidFilter.length || poStatusFilter.length || dateRange.from || dateRange.to || subconFilter.length || attr.active || isdpOwnerFilter.length || ibuyOwnerFilter.length);

  // Totals row — sums numeric columns across the loaded rows. DataTablePro
  // reorders / hides tfoot cells the same way it does the body, so the totals
  // stay aligned with their columns even after a Manage Table reshuffle.
  const totals = useMemo(() => {
    const sum = (k) => rows.reduce((a, r) => a + (Number(r[k]) || 0), 0);
    return {
      qty: sum("qty"),
      confirmed_qty: sum("confirmed_qty"),
      remaining_qty: sum("remaining_qty"),
      line_amount: sum("line_amount"),
      confirmed_amount: sum("confirmed_amount"),
      ms1_amount: sum("ms1_amount"),
      ms1_invoiced: sum("ms1_invoiced"),
      ms1_vat: sum("ms1_vat"),
      ms1_unbilled: sum("ms1_unbilled"),
      ms2_amount: sum("ms2_amount"),
      ms2_invoiced: sum("ms2_invoiced"),
      ms2_vat: sum("ms2_vat"),
      ms2_unbilled: sum("ms2_unbilled"),
    };
  }, [rows]);

  const selectedRows = useMemo(
    () => rows.filter((r) => selected.has(r.po_dispatch)),
    [rows, selected],
  );

  // Only allow invoicing when every selected row has a Ready milestone
  // (or MS1 already done with MS2 ready) — mirrors the retired Invoice
  // Tracker page's gating logic. Checks pic_status_stored (the raw column),
  // not pic_status_effective (which folds in the Work-Done-confirmation
  // fallback and would never equal "Ready for Invoice").
  const canInvoice = useMemo(() => {
    if (selectedRows.length === 0) return false;
    return selectedRows.every((r) => {
      const ms1 = (r.pic_status_stored || "").trim();
      const ms2 = (r.pic_status_ms2 || "").trim();
      const ms1Ready = ms1 === "Ready for Invoice";
      const ms2Ready = ms2 === "Ready for Invoice";
      const ms1Done = ms1 === "Commercial Invoice Submitted" || ms1 === "Commercial Invoice Closed";
      const ms2Zero = !(r.ms2_amount > 0);
      if (ms1Ready || ms2Ready) return true;
      if (ms1Done && ms2Zero) return false;
      if (ms1Done && !ms2Ready) return false;
      return false;
    });
  }, [selectedRows]);

  // Heads-up for the invoice modal: `linked_invoices_csv` (already fetched
  // with every row, "SI-0001|Draft, SI-0002|Submitted") tells us if a POID
  // already has an unsubmitted draft sitting around. Creating a Sales
  // Invoice never changes pic_status, so a row stays "Ready for Invoice"
  // even after a draft already exists for it — clicking Create again would
  // silently spin up a second draft for the same milestone. Not blocked
  // (a genuinely new invoice may be intended), just surfaced so it's not a
  // surprise, with a direct link to the existing draft.
  const draftInvoiceWarnings = useMemo(() => {
    const out = [];
    for (const r of selectedRows) {
      const csv = r.linked_invoices_csv;
      if (!csv) continue;
      const drafts = csv.split(", ")
        .map((entry) => entry.split("|"))
        .filter(([, status]) => status === "Draft")
        .map(([name]) => name);
      if (drafts.length) out.push({ po_dispatch: r.po_dispatch, poid: r.poid || r.po_dispatch, drafts });
    }
    return out;
  }, [selectedRows]);

  function openInvoiceModal() {
    setInvoiceResult(null);
    setShowInvoiceModal(true);
  }

  async function createInvoice() {
    if (!canInvoice || draftInvoiceWarnings.length > 0) return;
    setInvoiceBusy(true);
    setInvoiceResult(null);
    try {
      const poList = selectedRows.map((r) => r.po_dispatch);
      const res = await pmApi.createSalesInvoiceFromPic(poList, null);
      setInvoiceResult(res);
      await load();
    } catch (err) {
      setError(err.message || "Invoice creation failed");
      setShowInvoiceModal(false);
    } finally {
      setInvoiceBusy(false);
    }
  }

  async function copyPoids() {
    const { ok, message } = await copySelectedPoids(rows, selected, (r) => r.po_dispatch);
    if (ok) {
      setCopyErr(null);
      setToastMsg(message);
      setTimeout(() => setToastMsg(null), 4500);
    } else {
      setCopyErr(message);
      setTimeout(() => setCopyErr(null), 6000);
    }
  }

  function toggleRow(name) {
    setSelected((p) => {
      const next = new Set(p);
      next.has(name) ? next.delete(name) : next.add(name);
      return next;
    });
  }
  function toggleAll() {
    if (rows.length === 0) return;
    const dtpHidden = new Set(Array.from(document.querySelectorAll("tbody tr[data-tablepro-filtered]")).map((tr) => tr.dataset.docName).filter(Boolean));
    // Only rows within the current display limit — anything beyond it is
    // hidden via CSS (see displayLimit above), not a real filter, but
    // "select all" should still only ever act on what's actually shown.
    const visible = rows.slice(0, displayedCount).filter((r) => !dtpHidden.has(r.po_dispatch));
    if (visible.length > 0 && visible.every((r) => selected.has(r.po_dispatch))) {
      setSelected(new Set());
    } else {
      setSelected(new Set(visible.map((r) => r.po_dispatch)));
    }
  }

  function openEdit(row, initialTab) {
    setEditFor({ ...row, _initialTab: initialTab || null });
    setEditFields({
      pic_status: row.pic_status_stored || row.pic_status_effective || "",
      pic_status_ms2: row.pic_status_ms2 || "",
      isdp_owner: row.isdp_owner || "",
      ibuy_owner: row.ibuy_owner || "",
      pic_rejection_remark: row.pic_rejection_remark || "",
      pic_detail_remark: row.pic_detail_remark || "",
      pic_detail_remark_ms2: row.pic_detail_remark_ms2 || "",
      ms1_applied_date: row.ms1_applied_date || "",
      ms2_applied_date: row.ms2_applied_date || "",
      sqc_status: row.sqc_status || "",
      pat_status: row.pat_status || "",
      ms1_invoice_month: row.ms1_invoice_month || "",
      ms2_invoice_month: row.ms2_invoice_month || "",
      ms1_invoiced_date: row.ms1_invoiced_date ? String(row.ms1_invoiced_date).slice(0, 10) : "",
      ms2_invoiced_date: row.ms2_invoiced_date ? String(row.ms2_invoiced_date).slice(0, 10) : "",
      ms1_ibuy_inv_date: row.ms1_ibuy_inv_date || "",
      ms2_ibuy_inv_date: row.ms2_ibuy_inv_date || "",
      ms1_payment_received_date: row.ms1_payment_received_date || "",
      ms2_payment_received_date: row.ms2_payment_received_date || "",
    });
    setEditErr(null);
  }
  async function submitEdit() {
    if (!editFor) return;

    // Pre-validate before the round-trip
    const today = isoLocal(new Date());
    const futureDateFields = [
      ["ms1_applied_date", "MS1 Applied Date"],
      ["ms2_applied_date", "MS2 Applied Date"],
      ["ms1_ibuy_inv_date", "MS1 iBuy Invoice Date"],
      ["ms2_ibuy_inv_date", "MS2 iBuy Invoice Date"],
      ["ms1_payment_received_date", "MS1 Payment Received Date"],
      ["ms2_payment_received_date", "MS2 Payment Received Date"],
    ];
    for (const [key, label] of futureDateFields) {
      const val = editFields[key];
      if (val && val > today) {
        setEditErr(`${label} cannot be in the future.`);
        return;
      }
    }

    // A rejection has to say why — the server refuses it too, this just
    // says so before the round-trip.
    for (const ms of ["MS1", "MS2"]) {
      const statusKey = ms === "MS2" ? "pic_status_ms2" : "pic_status";
      const reasonErr = picRejectionReasonError(
        editFields[statusKey], editFields[picRejectionReasonKey(ms)]);
      if (reasonErr) { setEditErr(`${ms}: ${reasonErr}`); return; }
      const receivedKey = ms === "MS2" ? "ms2_payment_received_date" : "ms1_payment_received_date";
      if (editFields[statusKey] === PIC_PAID_STATUS && editFor[statusKey] !== PIC_PAID_STATUS
          && !editFields[receivedKey]) {
        setEditErr(`${ms}: Payment Received Date is required to set ${PIC_PAID_STATUS}.`);
        return;
      }
    }

    setEditBusy(true);
    setEditErr(null);
    try {
      // Empty strings on date / number fields → null so backend doesn't try to parse "".
      const payload = {};
      Object.entries(editFields).forEach(([k, v]) => {
        if (v === "" || v == null) payload[k] = null;
        else payload[k] = v;
      });
      const res = await pmApi.updatePicRow(editFor.po_dispatch, payload);
      setEditFor(null);
      setToastMsg(`Saved ${res?.poid || editFor.po_dispatch}.`);
      setTimeout(() => setToastMsg(null), 4500);
      await load();
    } catch (err) {
      setEditErr(err.message || "Save failed");
    } finally {
      setEditBusy(false);
    }
  }

  async function submitReject() {
    const targets = rejectNeedsIm.length ? rejectNeedsIm : Array.from(selected);
    if (!targets.length) return;
    if (!rejectRemark.trim()) { setRejectErr("Rejection remark is required."); return; }
    if (rejectNeedsIm.length && !rejectImPick) { setRejectErr("Pick an IM to notify, then retry."); return; }
    setRejectBusy(true);
    setRejectErr(null);
    try {
      const res = await pmApi.rejectPicLine(targets, rejectMilestone, rejectRemark.trim(), rejectImPick || undefined, rejectNewStatus || undefined);
      const ok = res?.summary?.updated_count ?? 0;
      const errs = res?.errors || [];
      const missingIm = errs.filter((e) => /no im assigned/i.test(e.error || "")).map((e) => e.po_dispatch);
      const otherErrs = errs.filter((e) => !/no im assigned/i.test(e.error || ""));

      if (ok > 0) {
        setToastMsg(`Rejected ${ok} POID${ok !== 1 ? "s" : ""} (${rejectMilestone}).`);
        setTimeout(() => setToastMsg(null), 4500);
        await load();
      }

      if (missingIm.length) {
        setRejectNeedsIm(missingIm);
        setSelected(new Set(missingIm));
        setRejectErr(`${missingIm.length} POID${missingIm.length !== 1 ? "s" : ""} have no IM assigned — pick one below, then click Retry.`);
        if (!rejectImOptions.length) {
          pmApi.listIMMasters({}).then((rows) => {
            setRejectImOptions((rows || []).map((r) => ({ id: r.name, label: r.full_name || r.name })));
          }).catch(() => {});
        }
      } else if (otherErrs.length) {
        setRejectNeedsIm([]);
        setRejectErr(otherErrs.map((e) => e.error).join("; "));
      } else {
        setShowReject(false);
        setRejectRemark("");
        setRejectNewStatus("");
        setRejectImPick("");
        setRejectNeedsIm([]);
        setSelected(new Set());
      }
    } catch (err) {
      setRejectErr(err.message || "Rejection failed");
    } finally {
      setRejectBusy(false);
    }
  }

  async function submitBulk() {
    if (!selected.size) return;
    const reasonErr = picRejectionReasonError(bulkStatus, bulkRemark);
    if (reasonErr) { setBulkErr(reasonErr); return; }
    const closing = bulkStatus === PIC_PAID_STATUS;
    if (closing && !bulkReceivedDate) { setBulkErr("Payment Received Date is required to close."); return; }
    if (closing && bulkReceivedDate > isoLocal(new Date())) { setBulkErr("Payment Received Date cannot be in the future."); return; }
    setBulkBusy(true);
    setBulkErr(null);
    try {
      const res = await pmApi.bulkUpdatePicStatus(Array.from(selected), bulkStatus, bulkMilestone, bulkRemark, bulkAppliedDate,
        closing ? bulkReceivedDate : "");
      const ok = res?.summary?.updated_count ?? 0;
      const errN = res?.summary?.error_count ?? 0;
      if (errN === 0) {
        setShowBulk(false);
        setBulkAppliedDate("");
        setToastMsg(`Updated ${ok} POID${ok !== 1 ? "s" : ""} → ${bulkStatus} (${bulkMilestone}).`);
        setTimeout(() => setToastMsg(null), 4500);
        setSelected(new Set());
        await load();
      } else {
        setBulkErr(`${ok} updated, ${errN} failed`);
      }
    } catch (err) {
      setBulkErr(err.message || "Bulk update failed");
    } finally {
      setBulkBusy(false);
    }
  }

  return (
    <div>
      <div className="page-header">
        <div>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            {role !== "pic" && (
              <button type="button" className="btn-secondary" onClick={() => navigate(-1)}
                style={{ padding: "4px 10px", fontSize: "0.78rem" }}>← Back</button>
            )}
            <h1 className="page-title">PIC Tracker</h1>
          </div>
          <div className="page-subtitle">Acceptance &amp; invoicing pipeline</div>
        </div>
        <PageSummary source="pic_rows" filters={summaryQuery}
          extra={{ stage: "active" }} />
        <div className="page-actions">
          <ExportExcelButton filename="pic-tracker" rows={rows.slice(0, displayedCount)} />
          <button type="button" className="btn-secondary" onClick={() => downloadPicTrackerCsv(rows.slice(0, displayedCount))} disabled={!displayedCount}>
            CSV
          </button>
          <button type="button" className="btn-secondary" onClick={load} disabled={loading}>
            {loading ? "Loading…" : "Refresh"}
          </button>
        </div>
      </div>

      {toastMsg && (
        <div className="notice success" style={{ margin: "0 16px 8px" }}>
          <span>✓</span> {toastMsg}
        </div>
      )}
      {copyErr && (
        <div className="notice error" style={{ margin: "0 16px 8px" }}>
          <span>!</span> {copyErr}
        </div>
      )}

      {/* KPI strip — true sums across every row matching the current filters,
          from the backend (see aggTotals), NOT just the loaded rows. */}
      <div style={{ display: "flex", gap: 8, margin: "0 16px 6px", flexWrap: "wrap", alignItems: "center" }}>
        <div style={{ display: "inline-flex", alignItems: "center", gap: 6, padding: "3px 10px", borderRadius: 999, background: "#eff6ff", color: "#1d4ed8", border: "1px solid #bfdbfe", fontSize: "0.74rem", fontWeight: 700 }}>
          <span style={{ opacity: 0.85 }}>MS1 Total</span> <span>SAR {money.format(aggTotals.ms1_amount)}</span>
        </div>
        <div style={{ display: "inline-flex", alignItems: "center", gap: 6, padding: "3px 10px", borderRadius: 999, background: "#fef2f2", color: "#b91c1c", border: "1px solid #fecaca", fontSize: "0.74rem", fontWeight: 700 }}>
          <span style={{ opacity: 0.85 }}>MS1 Invoiced</span> <span>SAR {money.format(aggTotals.ms1_invoiced)}</span>
        </div>
        <div style={{ display: "inline-flex", alignItems: "center", gap: 6, padding: "3px 10px", borderRadius: 999, background: "#ecfdf5", color: "#047857", border: "1px solid #a7f3d0", fontSize: "0.74rem", fontWeight: 700 }}>
          <span style={{ opacity: 0.85 }}>MS2 Total</span> <span>SAR {money.format(aggTotals.ms2_amount)}</span>
        </div>
        <div style={{ display: "inline-flex", alignItems: "center", gap: 6, padding: "3px 10px", borderRadius: 999, background: "#fffbeb", color: "#b45309", border: "1px solid #fde68a", fontSize: "0.74rem", fontWeight: 700 }}>
          <span style={{ opacity: 0.85 }}>MS2 Invoiced</span> <span>SAR {money.format(aggTotals.ms2_invoiced)}</span>
        </div>
      </div>

      <div className="toolbar">
        <input
          type="search"
          placeholder="Search POID, PO, Item, Project, DUID, Owner…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          onPaste={(e) => handleSearchPaste(e, setSearch)}
          style={{ minWidth: 280 }}
        />
        <SearchableSelect multi value={picFilter} onChange={setPicFilter} options={PIC_STATUSES} placeholder="All PIC Status (MS1)" minWidth={180} />
        <SearchableSelect multi value={picMs2Filter} onChange={setPicMs2Filter} options={PIC_STATUSES} placeholder="All PIC Status (MS2)" minWidth={180} />
        <SearchableSelect
              allowBlank multi value={projectFilter} onChange={setProjectFilter} options={projectOptions} placeholder="All Projects" minWidth={170} />
        <SearchableSelect
              allowBlank multi value={duidFilter} onChange={setDuidFilter} options={duidOptions} placeholder="All DUIDs" minWidth={150} />
        <SearchableSelect multi value={poStatusFilter} onChange={setPoStatusFilter} options={PO_STATUSES} placeholder="PO Status" minWidth={150} />
        <SearchableSelect allowBlank multi value={subconFilter} onChange={setSubconFilter} options={subconOptions} placeholder="Subcontract" minWidth={160} />
        <LineAttributeFilters attr={attr} />
        <SearchableSelect multi value={isdpOwnerFilter} onChange={setIsdpOwnerFilter} options={isdpOwnerOptions} placeholder="ISDP Owner" minWidth={140} />
        <SearchableSelect multi value={ibuyOwnerFilter} onChange={setIbuyOwnerFilter} options={ibuyOwnerOptions} placeholder="iBuy Owner" minWidth={140} />
        {/* <DateRangePicker value={dateRange} onChange={({ from, to }) => setDateRange({ from, to })} /> */}
        {hasFilters && (
          <button className="btn-secondary" onClick={() => { setSearch(""); setPicFilter([]); setPicMs2Filter([]); setProjectFilter([]); setDuidFilter([]); setPoStatusFilter([]); setDateRange({ from: "", to: "" }); setSubconFilter([]); attr.reset(); setIsdpOwnerFilter([]); setIbuyOwnerFilter([]); }}>
            Clear
          </button>
        )}
        <div className="toolbar-actions">
          {selected.size > 0 && (
            <span style={{ fontSize: "0.78rem", color: "#64748b", whiteSpace: "nowrap" }}>
              {selected.size} selected
            </span>
          )}
          <button type="button" className="btn-secondary" disabled={selected.size === 0} onClick={copyPoids}>
            Copy POIDs{selected.size > 0 ? ` (${selected.size})` : ""}
          </button>
          <button
            type="button"
            disabled={selected.size === 0}
            onClick={() => {
              setRejectErr(null); setRejectRemark(""); setRejectMilestone("MS1");
              const firstSel = rows.find((r) => selected.has(r.po_dispatch));
              setRejectNewStatus(currentPicStatusFor(firstSel, "MS1"));
              setRejectNeedsIm([]); setRejectImPick(""); setShowReject(true);
            }}
            style={{ padding: "6px 14px", background: selected.size > 0 ? "#dc2626" : "#f1f5f9", color: selected.size > 0 ? "#fff" : "#94a3b8", border: "none", borderRadius: 6, fontWeight: 600, cursor: selected.size > 0 ? "pointer" : "default", fontSize: "0.88rem" }}
          >
            Reject ({selected.size})
          </button>
          <button
            type="button"
            className="btn-primary"
            disabled={selected.size === 0}
            onClick={() => { setBulkErr(null); setBulkAppliedDate(""); setBulkReceivedDate(isoLocal(new Date())); setShowBulk(true); }}
          >
            Bulk Set Status ({selected.size})
          </button>
          <button
            type="button"
            className="btn-primary"
            disabled={!canInvoice}
            onClick={openInvoiceModal}
          >
            Create Sales Invoice
          </button>
        </div>
      </div>

      {error && (
        <div className="notice error" style={{ margin: "0 16px 8px" }}>
          <span>!</span> {error}
        </div>
      )}

      <div className="page-content">
        <DataTableWrapper scrollRef={tableScrollRef} loading={loading && rows.length > 0}>
          <table className="data-table" data-excel-filter-all="1" data-table-key="pic-tracker-v2">
              <thead>
                <tr>
                  <th style={{ width: 36 }}>
                    <input type="checkbox" checked={displayedCount > 0 && rows.slice(0, displayedCount).every((r) => selected.has(r.po_dispatch))} onChange={toggleAll} />
                  </th>
                  <th>Subcontract</th>
                  <th>Contract Model</th>
                  <th>POID</th>
                  <th>PO No</th>
                  <th>Customer</th>
                  <th>IM</th>
                  <th>PO Status</th>
                  <th>Project Domain</th>
                  <th>Project</th>
                  <th>Item</th>
                  <th>Description</th>
                  <th>DUID</th>
                  <th style={{ textAlign: "right" }}>Qty</th>
                  <th style={{ textAlign: "right" }}>Confirmed Qty</th>
                  <th style={{ textAlign: "right" }}>Remaining</th>
                  <th style={{ textAlign: "right" }}>Unit Price</th>
                  <th style={{ textAlign: "right" }}>Line Amount</th>
                  <th style={{ textAlign: "right" }}>Confirmed Amount</th>
                  <th>Tax Rate</th>
                  <th>Payment Terms</th>
                  <th>IM Status</th>
                  <th>PIC Status (MS1)</th>
                  <th>PIC Rejection Reason</th>
                  <th>ISDP Owner</th>
                  <th>iBuy Owner</th>
                  <th>Applied Date (MS1)</th>
                  <th>Invoicing Month (MS1)</th>
                  <th style={{ textAlign: "right" }}>MS1 %</th>
                  <th style={{ textAlign: "right" }}>MS1 Amt</th>
                  <th style={{ textAlign: "right" }}>MS1 Invoiced</th>
                  <th style={{ textAlign: "right" }}>MS1 VAT</th>
                  <th style={{ textAlign: "right" }}>MS1 Unbilled</th>
                  <th>PIC Status (MS2)</th>
                  <th>Applied Date (MS2)</th>
                  <th>Invoicing Month (MS2)</th>
                  <th style={{ textAlign: "right" }}>MS2 %</th>
                  <th style={{ textAlign: "right" }}>MS2 Amt</th>
                  <th style={{ textAlign: "right" }}>MS2 Invoiced</th>
                  <th style={{ textAlign: "right" }}>MS2 VAT</th>
                  <th>Linked Invoice</th>
                  <th data-excel-filter="0">Edit</th>
                </tr>
              </thead>
              <tbody>
                {rows.length === 0 ? (
                  <tr>
                    <td colSpan={42} style={{ padding: 0 }}>
                      {loading ? (
                        <div style={{ padding: 40, textAlign: "center", color: "#94a3b8" }}>Loading…</div>
                      ) : (
                        <div className="empty-state">
                          <div className="empty-icon">📑</div>
                          <h3>{hasFilters ? "No matching POIDs" : "No POIDs in the pipeline yet"}</h3>
                          <p>{hasFilters ? "Adjust your filters." : "POIDs appear here when their PO Dispatch is created."}</p>
                        </div>
                      )}
                    </td>
                  </tr>
                ) : visibleRows.map((r, idx) => (
                  <tr key={r.po_dispatch}
                      data-doc-name={r.po_dispatch}
                      className={selected.has(r.po_dispatch) ? "row-selected" : ""}
                      onClick={() => toggleRow(r.po_dispatch)}
                      style={idx >= displayLimit ? { display: "none" } : { cursor: "pointer" }}>
                    <td onClick={(e) => e.stopPropagation()}>
                      <input type="checkbox" checked={selected.has(r.po_dispatch)} onChange={() => toggleRow(r.po_dispatch)} />
                    </td>
                    <td style={{ fontSize: "0.82rem" }}><SubcontractorCell rows={r.subcontract_allocations} fallback={r.subcontractor} /></td>
                    <td style={{ fontSize: "0.82rem" }}>{r.contract_model || "—"}</td>
                    <td style={{ fontFamily: "monospace", fontSize: "0.78rem" }}>{r.poid || r.po_dispatch}</td>
                    <td>{r.po_no || "—"}</td>
                    <td style={{ fontSize: "0.82rem" }}>{r.customer || "—"}</td>
                    <td style={{ fontSize: "0.82rem" }} title={r.im || ""}>{r.im_full_name || "—"}</td>
                    <td><PoStatusBadge value={r.dispatch_status} /></td>
                    <td style={{ fontSize: "0.82rem" }}>{r.project_domain || "—"}</td>
                    <td title={r.project_name || ""}>{r.project_code || "—"}</td>
                    <td style={{ fontFamily: "monospace", fontSize: "0.78rem" }} title={r.item_description || ""}>{r.item_code || "—"}</td>
                    <td style={{ fontSize: "0.82rem", maxWidth: 240, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={r.item_description || ""}>{r.item_description || "—"}</td>
                    <td style={{ fontFamily: "monospace", fontSize: "0.78rem" }} title={r.site_name || ""}>{r.site_code || "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{r.qty != null ? qty.format(r.qty) : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: Number(r.confirmed_qty) > 0 && Number(r.confirmed_qty) < Number(r.qty) ? "#b45309" : undefined, fontWeight: Number(r.confirmed_qty) > 0 && Number(r.confirmed_qty) < Number(r.qty) ? 700 : undefined }}>{Number(r.confirmed_qty) > 0 ? qty.format(r.confirmed_qty) : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>
                      {Number(r.remaining_qty) > 0
                        ? <RemainderBadge remainingQty={r.remaining_qty} action={r.remaining_qty_action} fmt={qty} />
                        : "—"}
                    </td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{r.rate != null ? money.format(r.rate) : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", fontWeight: 600 }}>{money.format(r.line_amount || 0)}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: Number(r.confirmed_amount) > 0 && Number(r.confirmed_amount) < Number(r.line_amount) ? "#b45309" : undefined, fontWeight: 600 }}>{Number(r.confirmed_amount) > 0 ? money.format(r.confirmed_amount) : "—"}</td>
                    <td style={{ fontSize: "0.78rem" }}>{r.tax_rate || "—"}</td>
                    <td style={{ fontSize: "0.78rem", maxWidth: 220, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={r.payment_terms || ""}>{r.payment_terms || "—"}</td>
                    <td><IMStatusBadge value={r.im_submission_status} /></td>
                    <td><PicStatusBadge value={r.pic_status_effective} /></td>
                    <td style={{ fontSize: "0.78rem", maxWidth: 200, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", color: r.pic_rejection_remark ? "#b91c1c" : "#94a3b8" }} title={r.pic_rejection_remark || ""}>{r.pic_rejection_remark || "—"}</td>
                    <td style={{ fontSize: "0.78rem", maxWidth: 130, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={r.isdp_owner || ""}>{r.isdp_owner || "—"}</td>
                    <td style={{ fontSize: "0.78rem", maxWidth: 130, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={r.ibuy_owner || ""}>{r.ibuy_owner || "—"}</td>
                    <td style={{ fontSize: "0.78rem" }}>{r.ms1_applied_date ? String(r.ms1_applied_date).slice(0, 10) : "—"}</td>
                    <td style={{ fontSize: "0.78rem" }}>{r.ms1_invoice_month ? fmtMonthLabel(String(r.ms1_invoice_month)) : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{r.ms1_pct != null ? `${fmt.format(r.ms1_pct)}%` : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{money.format(r.ms1_amount || 0)}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: (r.ms1_invoiced || 0) > 0 ? "#047857" : "#94a3b8" }}>{money.format(r.ms1_invoiced || 0)}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: (r.ms1_vat || 0) > 0 ? "#64748b" : "#94a3b8" }}>{money.format(r.ms1_vat || 0)}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: (r.ms1_unbilled || 0) > 0 ? "#b45309" : "#94a3b8" }}>{money.format(r.ms1_unbilled || 0)}</td>
                    <td><PicMs2Badge value={r.pic_status_ms2} ms2Pct={r.ms2_pct} /></td>
                    <td style={{ fontSize: "0.78rem" }}>{r.ms2_applied_date ? String(r.ms2_applied_date).slice(0, 10) : "—"}</td>
                    <td style={{ fontSize: "0.78rem" }}>{r.ms2_invoice_month ? fmtMonthLabel(String(r.ms2_invoice_month)) : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{r.ms2_pct != null ? `${fmt.format(r.ms2_pct)}%` : "—"}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{money.format(r.ms2_amount || 0)}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: (r.ms2_invoiced || 0) > 0 ? "#047857" : "#94a3b8" }}>{money.format(r.ms2_invoiced || 0)}</td>
                    <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: (r.ms2_vat || 0) > 0 ? "#64748b" : "#94a3b8" }}>{money.format(r.ms2_vat || 0)}</td>
                    <td onClick={(e) => e.stopPropagation()}>
                      {(() => {
                        const csv = r.linked_invoices_csv;
                        if (!csv) return <span style={{ color: "#cbd5e1", fontSize: "0.78rem" }}>—</span>;
                        const entries = csv.split(", ").map((entry) => {
                          const parts = entry.split("|");
                          return { name: parts[0], status: parts[1] || "?" };
                        });
                        return (
                          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                            {entries.map((inv) => (
                              <a key={inv.name} href={`/app/sales-invoice/${inv.name}`} target="_blank" rel="noopener noreferrer"
                                style={{ fontSize: "0.78rem", fontWeight: 600, color: "#1d4ed8", whiteSpace: "nowrap" }}>
                                {inv.name}
                                <span style={{ fontSize: "0.66rem", color: inv.status === "Submitted" ? "#047857" : "#b45309", marginLeft: 6 }}>
                                  ({inv.status})
                                </span>
                              </a>
                            ))}
                          </div>
                        );
                      })()}
                    </td>
                    <td style={{ whiteSpace: "nowrap" }} onClick={(e) => e.stopPropagation()}>
                      <button type="button" className="btn-secondary" style={{ padding: "3px 10px", fontSize: "0.78rem" }} onClick={() => openEdit(r)}>
                        Edit
                      </button>
                      <button
                        type="button"
                        style={{ marginLeft: 5, padding: "3px 8px", fontSize: "0.78rem", border: "1px solid #cbd5e1", borderRadius: 5, background: "#f8fafc", cursor: "pointer", color: "#475569" }}
                        title="View attachments"
                        onClick={() => openEdit(r, "ATT")}
                      >
                        📎
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
              {rows.length > 0 && (
              <tfoot>
                {/* 42 columns: checkbox · Subcontract · Contract Model · POID · PO No · Customer · IM ·
                    PO Status · Project Domain · Project · Item · Description · DUID ·
                    Qty · Confirmed Qty · Remaining · Unit Price · Line Amount · Confirmed Amount ·
                    Tax Rate · Payment Terms · IM Status ·
                    PIC Status MS1 · PIC Rejection Reason · ISDP Owner · iBuy Owner ·
                    Applied MS1 · Invoicing Month MS1 · MS1% · MS1 Amt · MS1 Inv · MS1 VAT · MS1 Unb ·
                    PIC Status MS2 · Applied MS2 · Invoicing Month MS2 · MS2% · MS2 Amt · MS2 Inv · MS2 VAT ·
                    Linked Invoice · Edit */}
                <tr style={{ background: "#f1f5f9", fontWeight: 700 }}>
                  <td></td>{/* checkbox */}
                  <td style={{ fontSize: "0.78rem", color: "#475569" }} />
                    <td style={{ fontSize: "0.78rem", color: "#475569" }}>
                    {fmtInt.format(displayedCount)} row{displayedCount !== 1 ? "s" : ""}
                  </td>{/* Subcontract + Contract Model */}
                  <td></td>{/* POID */}
                  <td></td>{/* PO No */}
                  <td></td>{/* Customer */}
                  <td></td>{/* IM */}
                  <td></td>{/* PO Status */}
                  <td></td>{/* Project Domain */}
                  <td></td>{/* Project */}
                  <td></td>{/* Item */}
                  <td></td>{/* Description */}
                  <td></td>{/* DUID */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{qty.format(totals.qty)}</td>{/* Qty */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{totals.confirmed_qty ? qty.format(totals.confirmed_qty) : "—"}</td>{/* Confirmed Qty */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: totals.remaining_qty ? "#b45309" : undefined }}>{totals.remaining_qty ? qty.format(totals.remaining_qty) : "—"}</td>{/* Remaining */}
                  <td></td>{/* Unit Price */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{money.format(totals.line_amount)}</td>{/* Line Amount */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{totals.confirmed_amount ? money.format(totals.confirmed_amount) : "—"}</td>{/* Confirmed Amount */}
                  <td></td>{/* Tax Rate */}
                  <td></td>{/* Payment Terms */}
                  <td></td>{/* IM Status */}
                  <td></td>{/* PIC Status MS1 */}
                  <td></td>{/* PIC Rejection Reason */}
                  <td></td>{/* ISDP Owner */}
                  <td></td>{/* iBuy Owner */}
                  <td></td>{/* Applied MS1 */}
                  <td></td>{/* Invoicing Month MS1 */}
                  <td></td>{/* MS1 % */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{money.format(totals.ms1_amount)}</td>{/* MS1 Amt */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: "#047857" }}>{money.format(totals.ms1_invoiced)}</td>{/* MS1 Invoiced */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: "#64748b" }}>{money.format(totals.ms1_vat)}</td>{/* MS1 VAT */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: "#b45309" }}>{money.format(totals.ms1_unbilled)}</td>{/* MS1 Unbilled */}
                  <td></td>{/* PIC Status MS2 */}
                  <td></td>{/* Applied MS2 */}
                  <td></td>{/* Invoicing Month MS2 */}
                  <td></td>{/* MS2 % */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}>{money.format(totals.ms2_amount)}</td>{/* MS2 Amt */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: "#047857" }}>{money.format(totals.ms2_invoiced)}</td>{/* MS2 Invoiced */}
                  <td style={{ textAlign: "right", fontVariantNumeric: "tabular-nums", color: "#64748b" }}>{money.format(totals.ms2_vat)}</td>{/* MS2 VAT */}
                  <td></td>{/* Linked Invoice */}
                  <td></td>{/* Edit */}
                </tr>
              </tfoot>
              )}
            </table>
        </DataTableWrapper>
        {mounting && (
          // Deliberately NOT an overlay on the table — an overlay covers
          // whatever's currently scrolled into view, including rows that
          // already mounted fine, making them look blank/washed out too.
          // This just notes that the tail end is still filling in, without
          // touching the rows themselves.
          <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "6px 14px", fontSize: "0.78rem", color: "#64748b" }}>
            <span style={{ width: 12, height: 12, border: "2px solid rgba(29,78,216,0.18)", borderTopColor: "var(--blue, #1d4ed8)", borderRadius: "50%", animation: "spin 0.7s linear infinite" }} />
            Loading remaining rows…
          </div>
        )}
        <TableRowsLimitFooter
          placement="tableCard"
          loadedCount={displayedCount}
          filteredCount={displayedCount}
          filterActive={!!hasFilters}
        />
      </div>

      {editFor && (
        <EditPopover
          row={editFor}
          fields={editFields}
          setFields={setEditFields}
          onClose={() => setEditFor(null)}
          onSave={submitEdit}
          busy={editBusy}
          err={editErr}
          initialTab={editFor._initialTab}
        />
      )}

      {showReject && (
        <div style={{ position: "fixed", inset: 0, zIndex: 10001, background: "rgba(15,23,42,0.55)", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}
             onClick={rejectBusy ? undefined : () => setShowReject(false)}>
          <div style={{ background: "#fff", borderRadius: 12, padding: 20, width: "min(460px, 100%)", boxShadow: "0 25px 50px -12px rgba(0,0,0,0.25)" }}
               onClick={(e) => e.stopPropagation()}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
              <h3 style={{ margin: 0, fontSize: "1rem", color: "#991b1b" }}>
                Reject Work Done
                <span style={{ marginLeft: 8, fontSize: "0.82rem", color: "#64748b", fontWeight: 500 }}>· {(rejectNeedsIm.length || selected.size)} POID{(rejectNeedsIm.length || selected.size) !== 1 ? "s" : ""}</span>
              </h3>
              <button type="button" onClick={() => setShowReject(false)} disabled={rejectBusy} style={{ background: "none", border: "none", fontSize: 22, cursor: "pointer", color: "#94a3b8", lineHeight: 1 }}>&times;</button>
            </div>
            {!rejectNeedsIm.length && (
              <div className="form-group" style={{ marginBottom: 14 }}>
                <label style={{ fontSize: "0.78rem", fontWeight: 700, color: "#475569", textTransform: "uppercase", letterSpacing: "0.04em", display: "block", marginBottom: 4 }}>
                  Milestone
                </label>
                <select value={rejectMilestone} onChange={(e) => {
                  const ms = e.target.value;
                  setRejectMilestone(ms);
                  const firstSel = rows.find((r) => selected.has(r.po_dispatch));
                  setRejectNewStatus(currentPicStatusFor(firstSel, ms));
                }} disabled={rejectBusy}>
                  <option value="MS1">MS1 (1st Payment)</option>
                  <option value="MS2">MS2 (2nd Payment)</option>
                </select>
              </div>
            )}
            {!rejectNeedsIm.length && (
              <div className="form-group" style={{ marginBottom: 14 }}>
                <label style={{ fontSize: "0.78rem", fontWeight: 700, color: "#475569", textTransform: "uppercase", letterSpacing: "0.04em", display: "block", marginBottom: 4 }}>
                  Resulting Status
                </label>
                <select value={rejectNewStatus} onChange={(e) => setRejectNewStatus(e.target.value)} disabled={rejectBusy}>
                  {REJECT_STATUS_OPTIONS.map((s) => <option key={s} value={s}>{s}</option>)}
                </select>
              </div>
            )}
            <div className="form-group" style={{ marginBottom: 14 }}>
              <label style={{ fontSize: "0.78rem", fontWeight: 700, color: "#475569", textTransform: "uppercase", letterSpacing: "0.04em", display: "block", marginBottom: 4 }}>
                Rejection Remark <span style={{ color: "#ef4444" }}>*</span>
              </label>
              <textarea
                value={rejectRemark}
                onChange={(e) => setRejectRemark(e.target.value)}
                disabled={rejectBusy || !!rejectNeedsIm.length}
                rows={4}
                placeholder="Describe why this Work Done is being rejected…"
                style={{ width: "100%", padding: 8, border: "1px solid #e2e8f0", borderRadius: 6, fontSize: "0.88rem", resize: "vertical", boxSizing: "border-box" }}
              />
            </div>
            {!!rejectNeedsIm.length && (
              <div className="form-group" style={{ marginBottom: 14 }}>
                <label style={{ fontSize: "0.78rem", fontWeight: 700, color: "#475569", textTransform: "uppercase", letterSpacing: "0.04em", display: "block", marginBottom: 4 }}>
                  Assign IM to notify <span style={{ color: "#ef4444" }}>*</span>
                </label>
                <SearchableSelect
                  value={rejectImPick}
                  onChange={setRejectImPick}
                  options={rejectImOptions}
                  placeholder="Select IM…"
                  disabled={rejectBusy}
                  style={{ width: "100%" }}
                  triggerStyle={{ width: "100%", minWidth: "unset", boxSizing: "border-box" }}
                />
              </div>
            )}
            {rejectErr && <div className="notice error" style={{ marginBottom: 10 }}>{rejectErr}</div>}
            <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
              <button type="button" className="btn-secondary" onClick={() => setShowReject(false)} disabled={rejectBusy}>Cancel</button>
              <button type="button" onClick={submitReject} disabled={rejectBusy}
                style={{ padding: "6px 18px", background: "#dc2626", color: "#fff", border: "none", borderRadius: 6, fontWeight: 600, cursor: rejectBusy ? "default" : "pointer", fontSize: "0.9rem" }}>
                {rejectBusy ? "Submitting…" : rejectNeedsIm.length ? `Retry ${rejectNeedsIm.length} POID${rejectNeedsIm.length !== 1 ? "s" : ""}` : `Reject ${selected.size} POID${selected.size !== 1 ? "s" : ""}`}
              </button>
            </div>
          </div>
        </div>
      )}

      {showBulk && (
        <div style={{ position: "fixed", inset: 0, zIndex: 10000, background: "rgba(15,23,42,0.5)", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}
             onClick={bulkBusy ? undefined : () => setShowBulk(false)}>
          <div style={{ background: "#fff", borderRadius: 12, padding: 20, width: "min(440px, 100%)", boxShadow: "0 25px 50px -12px rgba(0,0,0,0.25)" }}
               onClick={(e) => e.stopPropagation()}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
              <h3 style={{ margin: 0, fontSize: "1rem" }}>Bulk Set PIC Status <span style={{ color: "#64748b", fontWeight: 500 }}>· {selected.size}</span></h3>
              <button type="button" onClick={() => setShowBulk(false)} disabled={bulkBusy} style={{ background: "none", border: "none", fontSize: 22, cursor: "pointer", color: "#94a3b8", lineHeight: 1 }}>&times;</button>
            </div>
            <div className="form-group" style={{ marginBottom: 10 }}>
              <label>Milestone</label>
              <select value={bulkMilestone} onChange={(e) => setBulkMilestone(e.target.value)} disabled={bulkBusy}>
                <option value="MS1">MS1 (1st Payment)</option>
                <option value="MS2">MS2 (2nd Payment)</option>
              </select>
            </div>
            <div className="form-group" style={{ marginBottom: 10 }}>
              <label>New Status</label>
              <select value={bulkStatus} onChange={(e) => setBulkStatus(e.target.value)} disabled={bulkBusy}>
                {PIC_STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
              </select>
            </div>
            <div className="form-group" style={{ marginBottom: 10 }}>
              <label>Applied Date (optional)</label>
              <input type="date" value={bulkAppliedDate} onChange={(e) => setBulkAppliedDate(e.target.value)} disabled={bulkBusy}
                style={{ width: "100%", boxSizing: "border-box", padding: "6px 8px", fontSize: "0.85rem", border: "1px solid #e2e8f0", borderRadius: 6 }} />
            </div>
            {bulkStatus === PIC_PAID_STATUS && (
              <div className="form-group" style={{ marginBottom: 10 }}>
                <label>Payment Received Date (required)</label>
                <input type="date" value={bulkReceivedDate} max={isoLocal(new Date())} onChange={(e) => setBulkReceivedDate(e.target.value)} disabled={bulkBusy}
                  style={{ width: "100%", boxSizing: "border-box", padding: "6px 8px", fontSize: "0.85rem", border: `1px solid ${bulkReceivedDate ? "#e2e8f0" : "#fca5a5"}`, borderRadius: 6 }} />
              </div>
            )}
            <div className="form-group" style={{ marginBottom: 10 }}>
              <label>Note (optional)</label>
              <textarea rows={2} value={bulkRemark} onChange={(e) => setBulkRemark(e.target.value)} disabled={bulkBusy}
                style={{ width: "100%", boxSizing: "border-box", padding: "6px 8px", fontSize: "0.85rem", border: "1px solid #e2e8f0", borderRadius: 6, resize: "vertical" }} />
            </div>
            {bulkErr && <div className="notice error" style={{ marginBottom: 10, fontSize: "0.82rem" }}><span>!</span> {bulkErr}</div>}
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 10 }}>
              <button type="button" className="btn-secondary" onClick={() => setShowBulk(false)} disabled={bulkBusy}>Cancel</button>
              <button type="button" className="btn-primary" onClick={submitBulk} disabled={bulkBusy}>
                {bulkBusy ? "Updating…" : `Update ${selected.size}`}
              </button>
            </div>
          </div>
        </div>
      )}

      {showInvoiceModal && selectedRows.length >= 1 && (
        <div style={{ position: "fixed", inset: 0, zIndex: 9999, background: "rgba(15,23,42,0.5)", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }} onClick={() => !invoiceBusy && setShowInvoiceModal(false)}>
          <div style={{ background: "#fff", borderRadius: 12, padding: 24, width: "min(500px, 96vw)", maxHeight: "90vh", overflow: "auto" }} onClick={(e) => e.stopPropagation()}>
            <h3 style={{ margin: "0 0 14px", fontSize: "1.05rem" }}>Create Sales Invoice — {selectedRows.length} line(s)</h3>

            {invoiceResult ? (
              <>
                <div className="notice success" style={{ marginBottom: 12 }}>
                  <span>✓</span> Sales Invoice <strong>{invoiceResult.sales_invoice}</strong> created with {invoiceResult.line_count || 1} item(s) — {invoiceResult.milestone}
                </div>
                <div style={{ display: "flex", gap: 10, justifyContent: "flex-end" }}>
                  <button type="button" className="btn-secondary" onClick={() => { setShowInvoiceModal(false); setInvoiceResult(null); }}>Close</button>
                  <a href={invoiceResult.invoice_url} target="_blank" rel="noopener noreferrer" className="btn-primary" style={{ textDecoration: "none", display: "inline-flex", alignItems: "center", padding: "8px 16px", borderRadius: 8, fontSize: "0.84rem" }}>
                    Open Invoice →
                  </a>
                </div>
              </>
            ) : (
              <>
                {draftInvoiceWarnings.length > 0 && (
                  <div className="notice error" style={{ marginBottom: 12, fontSize: "0.8rem" }}>
                    <span>!</span> Can't create — already has a draft invoice. Delete or cancel it first:
                    <div style={{ marginTop: 4 }}>
                      {draftInvoiceWarnings.map((w) => (
                        <div key={w.po_dispatch} style={{ padding: "2px 0" }}>
                          {w.poid} —{" "}
                          {w.drafts.map((name, i) => (
                            <span key={name}>
                              {i > 0 && ", "}
                              <a href={`/app/sales-invoice/${name}`} target="_blank" rel="noopener noreferrer" style={{ fontWeight: 700, textDecoration: "underline" }}>
                                {name}
                              </a>
                            </span>
                          ))}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                <div style={{ fontSize: "0.84rem", color: "#475569", marginBottom: 12 }}>
                  <strong>{selectedRows.length} line(s)</strong> selected
                  <div style={{ maxHeight: 120, overflow: "auto", marginTop: 6 }}>
                    {/* What the invoice will actually be for. On a line topped
                        up after part of it was billed, the milestone total is
                        no longer that figure — the unbilled remainder is. */}
                    {selectedRows.map((r) => {
                      const partMs1 = Number(r.ms1_invoiced) > 0;
                      const partMs2 = Number(r.ms2_invoiced) > 0;
                      const ms1 = partMs1 ? Math.max(Number(r.ms1_unbilled) || 0, 0) : Number(r.ms1_amount) || 0;
                      const ms2 = partMs2 ? Math.max(Number(r.ms2_unbilled) || 0, 0) : Number(r.ms2_amount) || 0;
                      return (
                        <div key={r.po_dispatch} style={{ fontSize: "0.76rem", padding: "3px 0" }}>
                          {r.poid || r.po_dispatch} · {r.customer || "—"} · MS1: SAR {money.format(ms1)} · MS2: SAR {money.format(ms2)}
                          {(partMs1 || partMs2) && (
                            <span style={{ marginLeft: 6, color: "#b45309", fontWeight: 600 }}>
                              (already invoiced SAR {money.format((Number(r.ms1_invoiced) || 0) + (Number(r.ms2_invoiced) || 0))})
                            </span>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
                <div style={{ display: "flex", gap: 10, justifyContent: "flex-end" }}>
                  <button type="button" className="btn-secondary" disabled={invoiceBusy} onClick={() => setShowInvoiceModal(false)}>Cancel</button>
                  <button type="button" className="btn-primary" disabled={invoiceBusy || draftInvoiceWarnings.length > 0} onClick={createInvoice}
                    title={draftInvoiceWarnings.length > 0 ? "Remove the row(s) with an existing draft, or delete/cancel that draft first" : undefined}>
                    {invoiceBusy ? "Creating…" : "Create Draft Invoice"}
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function EditPopover({ row, fields, setFields, onClose, onSave, busy, err, initialTab }) {
  const { role } = useAuth();
  const [tab, setTab] = useState(initialTab || "MS1");
  const [imAttachments, setImAttachments] = useState(null);
  const [imAttachLoading, setImAttachLoading] = useState(false);
  const [picAttachments, setPicAttachments] = useState(null);
  const [picAttachLoading, setPicAttachLoading] = useState(false);
  const [picUploadFile, setPicUploadFile] = useState(null);
  const [picUploadBusy, setPicUploadBusy] = useState(false);
  const [picUploadErr, setPicUploadErr] = useState(null);
  const [isdpOptions, setIsdpOptions] = useState([]);
  const [ibuyOptions, setIbuyOptions] = useState([]);
  const [quickBusy, setQuickBusy] = useState(false);
  const picFileRef = useRef(null);
  const set = (k, v) => setFields((f) => ({ ...f, [k]: v }));

  const reloadIsdp = () => pmApi.listISDPOwners().then((rows) => setIsdpOptions((rows || []).map((r) => ({ id: r.name, label: r.owner_name }))));
  const reloadIbuy = () => pmApi.listIBuyOwners().then((rows) => setIbuyOptions((rows || []).map((r) => ({ id: r.name, label: r.owner_name }))));

  useEffect(() => { reloadIsdp(); reloadIbuy(); }, []);

  async function createIsdp(name) {
    setQuickBusy(true);
    try {
      const doc = await pmApi.createISDPOwner(name);
      await reloadIsdp();
      set("isdp_owner", doc.name || name);
    } catch (e) { alert(e.message || "Failed to create ISDP Owner"); }
    finally { setQuickBusy(false); }
  }

  async function createIbuy(name) {
    setQuickBusy(true);
    try {
      const doc = await pmApi.createIBuyOwner(name);
      await reloadIbuy();
      set("ibuy_owner", doc.name || name);
    } catch (e) { alert(e.message || "Failed to create iBuy Owner"); }
    finally { setQuickBusy(false); }
  }

  useEffect(() => {
    if (tab !== "ATT") return;
    if (imAttachments === null && !imAttachLoading) {
      setImAttachLoading(true);
      pmApi.getPoDispatchImAttachments(row.po_dispatch)
        .then((files) => setImAttachments(Array.isArray(files) ? files : []))
        .catch(() => setImAttachments([]))
        .finally(() => setImAttachLoading(false));
    }
    if (role === "pic" && picAttachments === null && !picAttachLoading) {
      setPicAttachLoading(true);
      pmApi.getPoDispatchPicAttachments(row.po_dispatch)
        .then((files) => setPicAttachments(Array.isArray(files) ? files : []))
        .catch(() => setPicAttachments([]))
        .finally(() => setPicAttachLoading(false));
    }
  }, [tab, imAttachments, imAttachLoading, picAttachments, picAttachLoading, row.po_dispatch, role]);

  async function uploadPicFile(file) {
    if (!file) return;
    setPicUploadBusy(true);
    setPicUploadErr(null);
    try {
      await pmApi.uploadPicAttachment(row.po_dispatch, file);
      setPicUploadFile(null);
      if (picFileRef.current) picFileRef.current.value = "";
      setPicAttachments(null);
    } catch (e) {
      setPicUploadErr(e.message || "Upload failed");
    } finally {
      setPicUploadBusy(false);
    }
  }

  const ms1Status = fields.pic_status || row.pic_status_effective || "Work Not Done";
  const ms2Status = fields.pic_status_ms2 || "";
  const ms1Pct = Number(row.ms1_pct || 0);
  const ms2Pct = Number(row.ms2_pct || 0);
  const ms1Amt = Number(row.ms1_amount || 0);
  const ms2Amt = Number(row.ms2_amount || 0);
  const ms1Inv = Number(fields.ms1_invoiced ?? row.ms1_invoiced ?? 0);
  const ms2Inv = Number(fields.ms2_invoiced ?? row.ms2_invoiced ?? 0);
  const ms1Unb = Math.max(ms1Amt - ms1Inv, 0);
  const ms2Unb = Math.max(ms2Amt - ms2Inv, 0);
  const totalAmt = ms1Amt + ms2Amt;
  const totalInv = ms1Inv + ms2Inv;
  const invPct = totalAmt > 0 ? Math.round((totalInv / totalAmt) * 100) : 0;

  return (
    <div style={{ position: "fixed", inset: 0, zIndex: 10000, background: "rgba(15,23,42,0.55)", backdropFilter: "blur(2px)", display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}
         onClick={busy ? undefined : onClose}>
      <div style={{ background: "#f8fafc", borderRadius: 14, width: "min(820px, 100%)", maxHeight: "94vh", display: "flex", flexDirection: "column", overflow: "hidden", boxShadow: "0 25px 50px -12px rgba(0,0,0,0.35)" }}
           onClick={(e) => e.stopPropagation()}>

        {/* Hero header — gradient strip with key facts */}
        <div style={{
          padding: "16px 22px",
          background: "linear-gradient(135deg, #1e3a8a 0%, #4338ca 60%, #7c3aed 100%)",
          color: "#fff",
        }}>
          <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", gap: 16 }}>
            <div style={{ minWidth: 0, flex: 1 }}>
              <div style={{ fontSize: "0.7rem", textTransform: "uppercase", letterSpacing: "0.08em", opacity: 0.75, fontWeight: 700 }}>Invoice Tracking · POID</div>
              <div style={{ fontSize: "1.05rem", fontFamily: "ui-monospace, SFMono-Regular, monospace", fontWeight: 700, marginTop: 3, wordBreak: "break-all" }}>
                {row.poid || row.po_dispatch}
              </div>
              <div style={{ fontSize: "0.82rem", opacity: 0.9, marginTop: 6 }}>
                {row.project_code || "—"}{row.project_name ? <span style={{ opacity: 0.75 }}> · {row.project_name}</span> : null}
              </div>
              {row.item_description && (
                <div style={{ fontSize: "0.8rem", opacity: 0.82, marginTop: 4, maxWidth: 540, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={row.item_description}>
                  {row.item_code ? <span style={{ fontFamily: "monospace", marginRight: 6 }}>{row.item_code}</span> : null}
                  {row.item_description}
                </div>
              )}
            </div>
            <button type="button" onClick={onClose} disabled={busy}
              style={{ background: "rgba(255,255,255,0.15)", border: "none", color: "#fff", fontSize: 22, lineHeight: 1, padding: "4px 10px", borderRadius: 6, cursor: busy ? "default" : "pointer" }}>&times;</button>
          </div>

          {/* KPI strip */}
          <div style={{ display: "grid", gridTemplateColumns: "repeat(4, minmax(0,1fr))", gap: 8, marginTop: 12 }}>
            <HeroKPI label="Line Amount" value={money.format(row.line_amount || 0)} suffix="SAR" />
            <HeroKPI label="MS1 / MS2" value={`${ms1Pct.toFixed(0)}% / ${ms2Pct.toFixed(0)}%`} />
            <HeroKPI label="Invoiced" value={money.format(totalInv)} suffix="SAR" />
            <HeroKPI label="Progress" value={`${invPct}%`}>
              <div style={{ height: 4, background: "rgba(255,255,255,0.25)", borderRadius: 99, marginTop: 6, overflow: "hidden" }}>
                <div style={{ height: "100%", width: `${invPct}%`, background: invPct >= 100 ? "#10b981" : "#fff" }} />
              </div>
            </HeroKPI>
          </div>

          {/* Status chips */}
          <div style={{ display: "flex", gap: 8, marginTop: 14, flexWrap: "wrap" }}>
            <HeroChip label="PIC MS1" value={ms1Status} active={tab === "MS1"} onClick={() => setTab("MS1")} />
            <HeroChip label="PIC MS2" value={ms2Status || "—"} active={tab === "MS2"} onClick={() => setTab("MS2")} disabled={ms2Pct <= 0 && !ms2Status} />
            <HeroChip label="Acceptance" value={`${row.sqc_status || "SQC ?"} · ${row.pat_status || "PAT ?"}`} active={tab === "ACC"} onClick={() => setTab("ACC")} />
            <HeroChip label="📎" value="Attachments" active={tab === "ATT"} onClick={() => setTab("ATT")} />
            <HeroChip label="➖" value="Deductions" active={tab === "DED"} onClick={() => setTab("DED")} />
          </div>
        </div>

        {/* Body — single tab visible at a time, keeps the form short and focused. */}
        <div style={{ flex: 1, overflowY: "auto", padding: "16px 22px" }}>

          {/* Shared owner row — always visible across all tabs */}
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 16, background: "#fff", borderRadius: 10, padding: "14px 16px", border: "1px solid #e2e8f0" }}>
            {/* ISDP Owner */}
            <div>
              <div style={{ fontSize: "0.7rem", fontWeight: 700, textTransform: "uppercase", letterSpacing: "0.06em", color: "#64748b", marginBottom: 5 }}>ISDP Owner</div>
              <SearchableSelect value={fields.isdp_owner || ""} onChange={(v) => set("isdp_owner", v)} options={isdpOptions} placeholder="— select —" disabled={busy || quickBusy} style={{ width: "100%" }} triggerStyle={{ width: "100%", minWidth: "unset", boxSizing: "border-box" }} onCreateNew={createIsdp} />
            </div>
            {/* iBuy Owner */}
            <div>
              <div style={{ fontSize: "0.7rem", fontWeight: 700, textTransform: "uppercase", letterSpacing: "0.06em", color: "#64748b", marginBottom: 5 }}>iBuy Owner</div>
              <SearchableSelect value={fields.ibuy_owner || ""} onChange={(v) => set("ibuy_owner", v)} options={ibuyOptions} placeholder="— select —" disabled={busy || quickBusy} style={{ width: "100%" }} triggerStyle={{ width: "100%", minWidth: "unset", boxSizing: "border-box" }} onCreateNew={createIbuy} />
            </div>
          </div>

          {tab === "MS1" && (
            <MilestonePanel
              tone="blue"
              title="MS1 — 1st Payment"
              statusKey="pic_status"
              detailKey="pic_detail_remark"
              reasonKey="pic_rejection_remark"
              appliedKey="ms1_applied_date"
              invoicedKey="ms1_invoiced"
              invoiceMonthKey="ms1_invoice_month"
              ibuyDateKey="ms1_ibuy_inv_date"
              receivedKey="ms1_payment_received_date"
              pctLabel={`${ms1Pct.toFixed(0)}% of line`}
              amount={ms1Amt}
              invoiced={ms1Inv}
              unbilled={ms1Unb}

              fields={fields}
              set={set}
              busy={busy}
            />
          )}
          {tab === "MS2" && (
            <MilestonePanel
              tone="violet"
              title="MS2 — 2nd Payment"
              statusKey="pic_status_ms2"
              detailKey="pic_detail_remark_ms2"
              reasonKey="pic_detail_remark_ms2"
              appliedKey="ms2_applied_date"
              invoicedKey="ms2_invoiced"
              invoiceMonthKey="ms2_invoice_month"
              ibuyDateKey="ms2_ibuy_inv_date"
              receivedKey="ms2_payment_received_date"
              pctLabel={`${ms2Pct.toFixed(0)}% of line`}
              amount={ms2Amt}
              invoiced={ms2Inv}
              unbilled={ms2Unb}

              fields={fields}
              set={set}
              busy={busy}
            />
          )}
          {/* Payout deductions — the only entry point for an INET-crew line,
              which never appears on the Subcon PO page. */}
          {tab === "DED" && (
            <DeductionsPanel poDispatch={row.po_dispatch} poid={row.poid} />
          )}

          {tab === "ATT" && (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <Card title="IM Documents">
                {row?.im_confirmation_note && (
                  <div style={{ marginBottom: 12, padding: "10px 12px", background: "#eff6ff", border: "1px solid #bfdbfe", borderRadius: 8, fontSize: "0.85rem", color: "#1e40af" }}>
                    <div style={{ fontSize: "0.7rem", fontWeight: 700, color: "#3b82f6", textTransform: "uppercase", letterSpacing: "0.04em", marginBottom: 4 }}>IM Note</div>
                    {row.im_confirmation_note}
                  </div>
                )}
                {imAttachLoading ? (
                  <div style={{ color: "#94a3b8", textAlign: "center", padding: "12px 0" }}>Loading…</div>
                ) : !imAttachments || imAttachments.length === 0 ? (
                  <div style={{ color: "#94a3b8", textAlign: "center", padding: "12px 0", fontSize: "0.85rem" }}>No IM documents found.</div>
                ) : (() => {
                  const docReq = DOC_REQUIREMENTS[row.activity_type] || null;
                  const doc2Parts = docReq?.doc2?.parts;
                  const doc2Tone = { bg: "#f0fdf4", bd: "#bbf7d0", fg: "#14532d", tag: "#16a34a" };
                  const slots = [
                    { key: "im_doc1", label: docReq?.doc1Label || "Confirmation Mail", tag: "DOC1", tone: { bg: "#eff6ff", bd: "#bfdbfe", fg: "#1e40af", tag: "#3b82f6" } },
                    ...(doc2Parts
                      ? [
                          ...doc2Parts.map((p) => ({ key: p.slot, label: p.label, tag: "DOC2", tone: doc2Tone })),
                          { key: "im_doc2", label: docReq.doc2.label || "Supporting Documents", tag: "DOC2", tone: doc2Tone },
                        ]
                      : [{ key: "im_doc2", label: docReq?.doc2?.label || "Supporting Document", tag: "DOC2", tone: doc2Tone }]),
                    { key: "im_attachment", label: "Other Attachments", tag: "ATT", tone: { bg: "#f8fafc", bd: "#e2e8f0", fg: "#0f172a", tag: "#64748b" } },
                  ];
                  return (
                    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                      {slots.map(({ key, label, tag, tone }) => {
                        const files = imAttachments.filter((f) => f.attached_to_field === key);
                        if (!files.length) return null;
                        return (
                          <div key={key} style={{ border: `1px solid ${tone.bd}`, borderRadius: 8, overflow: "hidden" }}>
                            <div style={{ background: tone.bg, borderBottom: `1px solid ${tone.bd}`, padding: "6px 10px" }}>
                              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                                <span style={{ fontSize: "0.65rem", fontWeight: 700, color: tone.tag, textTransform: "uppercase", letterSpacing: "0.06em" }}>{tag}</span>
                                <span style={{ fontSize: "0.78rem", fontWeight: 600, color: tone.fg }}>{label}</span>
                              </div>
                              {(() => {
                                const slotDocReq = key === "im_doc2" ? docReq?.doc2 : key === "im_doc1" ? null : null;
                                return slotDocReq?.parts?.length > 0 ? (
                                  <div style={{ display: "flex", flexWrap: "wrap", gap: 3, marginTop: 4 }}>
                                    {slotDocReq.parts.map((p) => (
                                      <span key={p.slot || p} style={{ fontSize: "0.65rem", fontWeight: 600, padding: "1px 7px", borderRadius: 999, background: "#fff", color: tone.fg, border: `1px solid ${tone.bd}` }}>{p.label || p}</span>
                                    ))}
                                  </div>
                                ) : null;
                              })()}
                            </div>
                            <div style={{ display: "flex", flexDirection: "column", gap: 0 }}>
                              {files.map((f, i) => {
                                const isMsgFile = (f.file_name || "").toLowerCase().endsWith(".msg");
                                return (
                                  <a key={f.name} href={f.file_url} download={isMsgFile ? f.file_name : undefined}
                                    target={isMsgFile ? undefined : "_blank"} rel="noopener noreferrer"
                                    style={{ display: "flex", alignItems: "center", gap: 8, padding: "8px 12px", background: i % 2 === 0 ? "#fff" : tone.bg, textDecoration: "none", borderTop: i > 0 ? `1px solid ${tone.bd}` : "none" }}>
                                    <span style={{ fontSize: "1rem", flexShrink: 0 }}>{isMsgFile ? "✉️" : "📎"}</span>
                                    <div style={{ flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", fontSize: "0.85rem", color: "#1d4ed8" }}>{f.file_name}</div>
                                    {f.file_size ? (
                                      <span style={{ fontSize: "0.72rem", color: "#94a3b8", flexShrink: 0 }}>
                                        {f.file_size < 1024 * 1024 ? `${Math.round(f.file_size / 1024)} KB` : `${(f.file_size / (1024 * 1024)).toFixed(1)} MB`}
                                      </span>
                                    ) : null}
                                    {isMsgFile && <span style={{ fontSize: "0.68rem", color: "#64748b", flexShrink: 0 }}>↓ download</span>}
                                  </a>
                                );
                              })}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  );
                })()}
              </Card>

              {role === "pic" && (
                <Card title="PIC Documents">
                  <div style={{ fontSize: "0.78rem", color: "#64748b", marginBottom: 10 }}>
                    Files uploaded by PIC for this POID.
                  </div>
                  <label style={{
                    display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center",
                    gap: 6, padding: "12px 16px", border: "2px dashed #cbd5e1", borderRadius: 8,
                    cursor: "pointer", background: "#f8fafc", color: "#64748b", fontSize: "0.82rem", marginBottom: 8,
                  }}>
                    <span style={{ fontSize: "1.3rem" }}>📁</span>
                    <span>{picUploadFile ? picUploadFile.name : "Click to select a file to upload"}</span>
                    <input
                      ref={picFileRef}
                      type="file"
                      style={{ display: "none" }}
                      onChange={(e) => { setPicUploadFile(e.target.files[0] || null); setPicUploadErr(null); }}
                    />
                  </label>
                  {picUploadFile && (
                    <div style={{ marginBottom: 8 }}>
                      {picUploadErr && <div className="notice error" style={{ marginBottom: 6 }}>{picUploadErr}</div>}
                      <button type="button" onClick={() => uploadPicFile(picUploadFile)} disabled={picUploadBusy}
                        style={{ width: "100%", padding: "6px 12px", background: "#1d4ed8", color: "#fff", border: "none", borderRadius: 6, fontWeight: 600, cursor: picUploadBusy ? "default" : "pointer", fontSize: "0.88rem" }}>
                        {picUploadBusy ? "Uploading…" : "Upload"}
                      </button>
                    </div>
                  )}
                  {picAttachLoading ? (
                    <div style={{ color: "#94a3b8", textAlign: "center", padding: "10px 0" }}>Loading…</div>
                  ) : !picAttachments || picAttachments.length === 0 ? (
                    <div style={{ color: "#94a3b8", textAlign: "center", padding: "10px 0", fontSize: "0.85rem" }}>No PIC documents yet.</div>
                  ) : (
                    <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
                      {picAttachments.map((f) => (
                        <a key={f.name} href={f.file_url} target="_blank" rel="noopener noreferrer"
                          style={{ display: "flex", alignItems: "center", gap: 8, padding: "7px 10px", background: "#f8fafc", border: "1px solid #e2e8f0", borderRadius: 7, textDecoration: "none" }}>
                          <span style={{ fontSize: "1.1rem", flexShrink: 0 }}>📎</span>
                          <span style={{ flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", fontSize: "0.85rem", color: "#1d4ed8" }}>{f.file_name}</span>
                          {f.file_size ? (
                            <span style={{ fontSize: "0.72rem", color: "#94a3b8", flexShrink: 0 }}>
                              {f.file_size < 1024 * 1024 ? `${Math.round(f.file_size / 1024)} KB` : `${(f.file_size / (1024 * 1024)).toFixed(1)} MB`}
                            </span>
                          ) : null}
                        </a>
                      ))}
                    </div>
                  )}
                </Card>
              )}
            </div>
          )}
          {tab === "ACC" && (
            <Card title="Acceptance Gates">
              <div style={{ fontSize: "0.78rem", color: "#64748b", marginBottom: 10 }}>
                Huawei's site / acceptance gates. Both must pass before MS1 can move past <strong>Under Process to Apply</strong>.
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 12 }}>
                <Field label="SQC Status">
                  <input type="text" value={fields.sqc_status || ""} onChange={(e) => set("sqc_status", e.target.value)} disabled={busy}
                    placeholder="e.g. SQC Closed" style={fieldInputStyle} />
                </Field>
                <Field label="PAT Status">
                  <input type="text" value={fields.pat_status || ""} onChange={(e) => set("pat_status", e.target.value)} disabled={busy}
                    placeholder="e.g. Accepted" style={fieldInputStyle} />
                </Field>
                <Field label="Remaining Milestone %">
                  <span style={{ fontSize: "0.88rem", fontWeight: 700, fontFamily: "JetBrains Mono, ui-monospace, monospace", color: "var(--text)" }}>
                    {row.remaining_milestone_pct != null ? `${Number(row.remaining_milestone_pct).toFixed(0)}%` : "—"}
                  </span>
                </Field>
              </div>
              {row.im_rejection_remark && (
                <div style={{ marginTop: 14, padding: "10px 12px", background: "rgba(239,68,68,0.06)", border: "1px solid #fecaca", borderRadius: 8, fontSize: "0.82rem", color: "#7f1d1d" }}>
                  <div style={{ fontWeight: 700, marginBottom: 4 }}>IM Rejection Remark</div>
                  <div>{row.im_rejection_remark}</div>
                </div>
              )}
            </Card>
          )}
        </div>

        {/* Sticky footer with errors + save */}
        <div style={{ borderTop: "1px solid #e2e8f0", background: "#fff", padding: "12px 22px", display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10 }}>
          <div style={{ flex: 1, minWidth: 0, fontSize: "0.78rem", color: "#94a3b8" }}>
            {err
              ? <span style={{ color: "#b91c1c", fontWeight: 600 }}>⚠ {err}</span>
              : <span>Changes save with audit trail · validate hook recomputes amounts.</span>}
          </div>
          <div style={{ display: "flex", gap: 10 }}>
            <button type="button" className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
            <button type="button" className="btn-primary" onClick={onSave} disabled={busy}>{busy ? "Saving…" : "Save"}</button>
          </div>
        </div>
      </div>
    </div>
  );
}

function HeroKPI({ label, value, suffix, children }) {
  return (
    <div style={{ background: "rgba(255,255,255,0.10)", borderRadius: 8, padding: "8px 10px" }}>
      <div style={{ fontSize: "0.62rem", textTransform: "uppercase", letterSpacing: "0.08em", opacity: 0.75, fontWeight: 700 }}>{label}</div>
      <div style={{ fontSize: "0.92rem", fontWeight: 700, marginTop: 2, fontVariantNumeric: "tabular-nums" }}>
        {value}{suffix ? <span style={{ marginLeft: 4, fontSize: "0.7rem", opacity: 0.75, fontWeight: 600 }}>{suffix}</span> : null}
      </div>
      {children}
    </div>
  );
}

function HeroChip({ label, value, active, onClick, disabled }) {
  return (
    <button type="button" onClick={disabled ? undefined : onClick} disabled={disabled}
      style={{
        background: active ? "#fff" : "rgba(255,255,255,0.12)",
        color: active ? "#1e3a8a" : "#fff",
        border: "none",
        padding: "6px 12px",
        borderRadius: 999,
        fontSize: "0.74rem",
        fontWeight: 700,
        cursor: disabled ? "default" : "pointer",
        opacity: disabled ? 0.45 : 1,
        display: "inline-flex",
        gap: 6,
        alignItems: "center",
      }}>
      <span style={{ opacity: 0.75 }}>{label}</span>
      <span>{value || "—"}</span>
    </button>
  );
}

function Card({ title, children, accent }) {
  return (
    <div style={{ background: "#fff", border: `1px solid ${accent || "#e2e8f0"}`, borderRadius: 10, padding: "14px 16px", boxShadow: "0 1px 2px rgba(15,23,42,0.04)" }}>
      {title && (
        <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "#0f172a", marginBottom: 10, display: "flex", alignItems: "center", gap: 8 }}>
          {title}
        </div>
      )}
      {children}
    </div>
  );
}

const fieldInputStyle = {
  width: "100%",
  boxSizing: "border-box",
  padding: "7px 10px",
  fontSize: "0.85rem",
  border: "1px solid #e2e8f0",
  borderRadius: 6,
  background: "#fff",
};
const fieldTextareaStyle = { ...fieldInputStyle, resize: "vertical", minHeight: 60 };

const INV_MONTH_NAMES = ["January","February","March","April","May","June",
  "July","August","September","October","November","December"];

function fmtMonthLabel(ym) {
  const [y, m] = ym.split("-");
  return `${INV_MONTH_NAMES[parseInt(m, 10) - 1]} ${y}`;
}

function buildMonthOpts(curValue) {
  const today = new Date();
  const s = new Set();
  for (let i = 0; i < 12; i++) {
    const d = new Date(today.getFullYear(), today.getMonth() + i, 1);
    s.add(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`);
  }
  const cur = (curValue || "").slice(0, 7);
  if (cur && /^\d{4}-\d{2}$/.test(cur)) s.add(cur);
  return Array.from(s).filter((m) => /^\d{4}-\d{2}$/.test(m)).sort().reverse();
}

function InvoiceMonthSelect({ value, onChange, disabled }) {
  const cur = (value || "").slice(0, 7);
  const opts = buildMonthOpts(value);
  return (
    <select value={cur} onChange={(e) => onChange(e.target.value ? `${e.target.value}-01` : "")}
      disabled={disabled}
      style={{ width: "100%", boxSizing: "border-box", padding: "7px 10px", fontSize: "0.85rem", border: "1px solid #e2e8f0", borderRadius: 6, background: "#fff" }}>
      <option value="">— Select month —</option>
      {opts.map((m) => <option key={m} value={m}>{fmtMonthLabel(m)}</option>)}
    </select>
  );
}

function MilestonePanel({
  tone, title, pctLabel, amount, invoiced, unbilled,
  statusKey, detailKey, reasonKey, appliedKey, invoicedKey,
  invoiceMonthKey, ibuyDateKey, receivedKey,
  fields, set, busy,
}) {
  // A Rejected status is the IM's to-do list, so it must carry a reason.
  const needsReason = isPicRejection(fields[statusKey]);
  const reasonInDetail = reasonKey === detailKey;
  const reasonMissing = needsReason && !String(fields[reasonKey] || "").trim();
  const accentBorder = tone === "violet" ? "#ddd6fe" : "#bfdbfe";
  const accentTextColor = tone === "violet" ? "#6d28d9" : "#1d4ed8";
  return (
    <Card accent={accentBorder} title={
      <span style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
        <span style={{ display: "inline-block", padding: "2px 8px", borderRadius: 999, fontSize: "0.7rem", fontWeight: 700,
          background: tone === "violet" ? "rgba(139,92,246,0.10)" : "rgba(59,130,246,0.10)",
          color: accentTextColor }}>{title}</span>
        <span style={{ color: "#94a3b8", fontWeight: 500, fontSize: "0.74rem" }}>{pctLabel}</span>
      </span>
    }>
      {/* Mini stat row */}
      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 10, marginBottom: 12 }}>
        <Stat label="Amount" value={money.format(amount)} fg="#0f172a" />
        <Stat label="Invoiced" value={money.format(invoiced)} fg={invoiced > 0 ? "#047857" : "#94a3b8"} />
        <Stat label="Unbilled" value={money.format(unbilled)} fg={unbilled > 0 ? "#b45309" : "#94a3b8"} />
      </div>

      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
        <Field label="PIC Status">
          <select value={fields[statusKey] || ""} disabled={busy} style={fieldInputStyle}
            onChange={(e) => {
              set(statusKey, e.target.value);
              if (e.target.value === PIC_PAID_STATUS && !fields[receivedKey]) set(receivedKey, isoLocal(new Date()));
            }}>
            <option value="">—</option>
            {PIC_STATUSES.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </Field>
        {needsReason && !reasonInDetail && (
          <div style={{ gridColumn: "1 / -1" }}>
            <Field label="Rejection Reason (required)">
              <textarea rows={2} value={fields[reasonKey] || ""} onChange={(e) => set(reasonKey, e.target.value)} disabled={busy}
                style={reasonMissing ? { ...fieldTextareaStyle, borderColor: "#fca5a5", background: "#fef2f2" } : fieldTextareaStyle}
                placeholder="What the IM has to correct before resubmitting" />
            </Field>
          </div>
        )}
        <div style={{ gridColumn: "1 / -1" }}>
          <Field label={needsReason && reasonInDetail
            ? "Detail Remarks / Rejection Reason (required)" : "Detail Remarks / Dependency"}>
            <textarea rows={2} value={fields[detailKey] || ""} onChange={(e) => set(detailKey, e.target.value)} disabled={busy}
              style={needsReason && reasonInDetail && reasonMissing
                ? { ...fieldTextareaStyle, borderColor: "#fca5a5", background: "#fef2f2" } : fieldTextareaStyle}
              placeholder="Outstanding dependency, blocker, or note" />
          </Field>
        </div>
        <Field label="Applied Date">
          <input type="date" value={fields[appliedKey] || ""} onChange={(e) => set(appliedKey, e.target.value)} disabled={busy} style={fieldInputStyle} />
        </Field>
        <Field label="Invoiced Amount (SAR)">
          <span style={{ fontSize: "0.88rem", fontWeight: 700, fontFamily: "JetBrains Mono, ui-monospace, monospace", color: "var(--text)" }}>
            SAR {money.format(invoiced || 0)}
          </span>
        </Field>
        <Field label="Invoicing Month">
          <InvoiceMonthSelect
            value={fields[invoiceMonthKey] || ""}
            onChange={(v) => set(invoiceMonthKey, v)}
            disabled={busy}
          />
        </Field>
        <Field label="IBUY / INV Date">
          <input type="date" value={fields[ibuyDateKey] || ""} onChange={(e) => set(ibuyDateKey, e.target.value)} disabled={busy} style={fieldInputStyle} />
        </Field>
        <Field label={fields[statusKey] === PIC_PAID_STATUS ? "Payment Received Date (required)" : "Payment Received Date"}>
          <input type="date" value={fields[receivedKey] || ""} max={isoLocal(new Date())} onChange={(e) => set(receivedKey, e.target.value)} disabled={busy}
            style={fields[statusKey] === PIC_PAID_STATUS && !fields[receivedKey]
              ? { ...fieldInputStyle, borderColor: "#fca5a5", background: "#fef2f2" } : fieldInputStyle} />
        </Field>
      </div>
    </Card>
  );
}

function Stat({ label, value, fg }) {
  return (
    <div style={{ background: "#f8fafc", border: "1px solid #e2e8f0", borderRadius: 8, padding: "8px 10px" }}>
      <div style={{ fontSize: "0.62rem", textTransform: "uppercase", letterSpacing: "0.06em", color: "#64748b", fontWeight: 700 }}>{label}</div>
      <div style={{ fontSize: "0.95rem", fontWeight: 700, color: fg || "#0f172a", marginTop: 2, fontVariantNumeric: "tabular-nums" }}>{value}</div>
    </div>
  );
}

function Field({ label, children }) {
  return (
    <label style={{ display: "block" }}>
      <div style={{ fontSize: "0.7rem", fontWeight: 700, color: "#475569", marginBottom: 4, textTransform: "uppercase", letterSpacing: "0.04em" }}>{label}</div>
      {children}
    </label>
  );
}
