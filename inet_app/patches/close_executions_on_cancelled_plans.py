"""Cancel the executions still open on plans that were already cancelled.

Cancelling a plan used to leave its executions as they were; it now closes
them (_close_executions_of_cancelled_plans). This applies the same to the
plans cancelled before that: 171 executions on the production copy (2 Nov
2026) still read "In Progress" on a cancelled plan. Every list already hides
them, so no figure moves. Completed executions and any carrying a Work Done
are left alone. Idempotent.
"""

import frappe


def execute():
    from inet_app.api.command_center import _close_executions_of_cancelled_plans

    plans = frappe.db.sql_list(
        """
        SELECT DISTINCT rp.name FROM `tabRollout Plan` rp
        JOIN `tabDaily Execution` de ON de.rollout_plan = rp.name
        WHERE rp.plan_status = 'Cancelled'
          AND IFNULL(de.execution_status, '') NOT IN ('Completed', 'Cancelled')
        """
    ) or []
    closed = []
    for i in range(0, len(plans), 500):
        closed += _close_executions_of_cancelled_plans(plans[i:i + 500])
    frappe.db.commit()
    print(f"close_executions_on_cancelled_plans: {len(closed)} executions cancelled on {len(plans)} cancelled plans")
