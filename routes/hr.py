from collections import defaultdict
from datetime import date, datetime
import logging

from flask import flash, redirect, render_template, request, url_for
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError

from models import (
    ChartOfAccount, Employee, EmployeeAttendance, EmployeeSalaryPayment, PayrollSlip, db,
)
from services.authz import filter_hidden_treasuries, user_can_see_account
from services.accounting import (
    PeriodClosedError, as_float, as_int, assert_period_open, build_account_balances,
    build_account_statement, employee_code_taken, find_closed_period, get_account_by_code,
    adopt_chart_code, find_account_by_person, find_employee_accounts, get_or_create_employee_account, is_treasury_account, next_employee_code, normalize_payment_method, registration_block_message,
    persist_synced, purge_employee_party, rename_party_account, sync_employee_salary_payment_journal, sync_journal_related_accounts,
    sync_payroll_slip_journal, posted_source_journal,
)
from services.immutability import JOURNAL_SOURCED_LOCK_MESSAGE

EMPLOYEE_TAG_OPTIONS = ["موظف", "محاسب", "مهندس", "إداري", "سائق", "مورد", "مقاول", "فني"]
ATTENDANCE_STATUSES = [
    "حضور",
    "غياب",
    "تأخير",
    "استئذان",
    "إجازة اعتيادية",
    "إجازة مرضية",
    "إجازة عارضة",
    "إجازة بدون أجر",
    "إجازة",
]
WORK_DAY_STATUSES = {
    "حضور", "انصراف", "تأخير", "استئذان",
    "إجازة اعتيادية", "إجازة مرضية", "إجازة عارضة", "إجازة",
}
VACATION_STATUSES = {"إجازة اعتيادية", "إجازة مرضية", "إجازة عارضة", "إجازة"}
ABSENT_STATUSES = {"غياب", "إجازة بدون أجر"}
PAYROLL_MONTH_DAYS = 30
HR_SELECTION_ERROR = "حدد موظفًا واحدًا على الأقل لإتمام الإجراء. علّم على المربع بجانب الاسم، أو استخدم اختيار الكل."
PAYSLIP_COMPANY_NAME = "شركة السيد الشيخ للمقاولات العمومية"
logger = logging.getLogger(__name__)
PAYSLIP_FINANCE_MANAGER = "IBRAHIM ABD ALKREEM"
ARABIC_WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]


def _current_month():
    return date.today().strftime("%Y-%m")


def _default_daily_rate(basic_salary):
    basic = float(as_float(basic_salary) or 0)
    return round(basic / PAYROLL_MONTH_DAYS, 2) if basic else 0.0


def _payable_work_days(work_days):
    return min(max(float(as_float(work_days) or 0), 0.0), PAYROLL_MONTH_DAYS)


def _default_earned_salary(basic_salary, work_days, daily_rate=0):
    basic = float(as_float(basic_salary) or 0)
    days = _payable_work_days(work_days)
    if basic:
        return round(basic * days / PAYROLL_MONTH_DAYS, 2)
    rate = float(as_float(daily_rate) or 0)
    if rate:
        return round(rate * days, 2)
    return 0.0


def _daily_deduction_amount(days, daily_rate):
    return round(max(as_float(days), 0.0) * as_float(daily_rate), 2)


def _selected_ids(name, fallback_name=None):
    selected = {as_int(value) for value in request.form.getlist(name) if as_int(value)}
    select_all = (request.form.get("hr_select_all") or "").strip().lower() in {"1", "on", "true", "yes"}
    if select_all and fallback_name:
        selected |= {as_int(value) for value in request.form.getlist(fallback_name) if as_int(value)}
    return selected


def _apply_attendance_salary(slip):
    slip.daily_rate = _default_daily_rate(slip.basic_salary)
    slip.earned_salary = _default_earned_salary(slip.basic_salary, slip.work_days, slip.daily_rate)


def _payroll_period_locked(period_month, slip=None):
    entry_date = (slip.date if slip and slip.date else None) or _month_last_day(period_month)
    return find_closed_period(entry_date) is not None


def _apply_employee_basic_to_slip(slip, employee):
    slip.basic_salary = employee.basic_salary or 0
    _apply_attendance_salary(slip)
    sync_payroll_slip_journal(slip, commit=False, check_period=False)


def _sync_employee_salary_to_open_slips(employee):
    updated = []
    locked = []
    for slip in PayrollSlip.query.filter_by(employee_id=employee.id).all():
        if _payroll_period_locked(slip.period_month, slip):
            locked.append(slip.period_month)
            continue
        _apply_employee_basic_to_slip(slip, employee)
        updated.append(slip.period_month)
    return updated, locked


def _money_eq(left, right):
    return round(float(as_float(left) or 0), 2) == round(float(as_float(right) or 0), 2)


def _normalize_open_slip_pay(slip, employee=None):
    """يثبّت أيام الصرف على 30 كحد أقصى ويعيد حساب الراتب الأساسي المفتوح."""
    if slip is None or _payroll_period_locked(slip.period_month, slip):
        return False
    new_basic = employee.basic_salary if employee is not None else slip.basic_salary
    days = _payable_work_days(slip.work_days)
    daily = _default_daily_rate(new_basic)
    earned = _default_earned_salary(new_basic, days, daily)
    if (
        _money_eq(slip.work_days, days)
        and _money_eq(slip.basic_salary, new_basic)
        and _money_eq(slip.daily_rate, daily)
        and _money_eq(slip.earned_salary, earned)
    ):
        return False
    slip.basic_salary = new_basic or 0
    slip.work_days = days
    _apply_attendance_salary(slip)
    if slip.status == "مرحل":
        sync_payroll_slip_journal(slip, commit=False, check_period=False)
    return True


def _refresh_open_month_salary_from_employees(period_month, employees):
    if _payroll_period_locked(period_month):
        return False
    changed = False
    slips = {
        slip.employee_id: slip
        for slip in PayrollSlip.query.filter_by(period_month=period_month).all()
    }
    for employee in employees:
        slip = slips.get(employee.id)
        if slip is None:
            continue
        if _normalize_open_slip_pay(slip, employee):
            changed = True
    if changed:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("failed to normalize open payroll month=%s", period_month)
            return False
    return changed


def _sheet_month_label(period_month):
    raw = (period_month or "").strip()
    if len(raw) >= 7 and raw[4] == "-":
        return f"{raw[5:7]}-{raw[:4]}"
    return raw


def _hr_print_meta(title):
    now = datetime.now()
    today_iso = date.today().isoformat()
    hour = now.hour % 12 or 12
    suffix = "م" if now.hour >= 12 else "ص"
    return {
        "company_name": PAYSLIP_COMPANY_NAME,
        "finance_manager": PAYSLIP_FINANCE_MANAGER,
        "finance_manager_title": "المدير المالي والإداري",
        "print_department": "قسم الموارد البشرية",
        "print_signer_title": "مدير الموارد البشرية",
        "print_title": title,
        "print_date": today_iso,
        "print_time": f"{hour}:{now.strftime('%M')} {suffix}",
        "weekday_name": _arabic_weekday(today_iso),
    }


def _arabic_weekday(value):
    raw = (value or "")[:10]
    try:
        year, month, day = [int(part) for part in raw.split("-")]
        return ARABIC_WEEKDAYS[date(year, month, day).weekday()]
    except (TypeError, ValueError):
        return ""


def _normalize_month(value):
    raw = (value or "").strip()
    if len(raw) >= 7 and raw[4] == "-":
        return raw[:7]
    return _current_month()


def _month_last_day(period_month):
    return f"{period_month}-{PAYROLL_MONTH_DAYS:02d}"


def _empty_attendance_stats():
    return {
        "work_days": 0.0,
        "vacation_days": 0.0,
        "absent_days": 0.0,
        "draft_days": 0.0,
        "posted_days": 0.0,
        "total_days": 0.0,
    }


def _attendance_stats(period_month, include_drafts=False):
    stats = defaultdict(_empty_attendance_stats)
    rows = EmployeeAttendance.query.filter(EmployeeAttendance.date.like(f"{period_month}%")).all()
    for row in rows:
        is_draft = (getattr(row, "record_status", None) or "مرحل") == "مسودة"
        if is_draft:
            stats[row.employee_id]["draft_days"] += 1
            if not include_drafts:
                continue
        else:
            stats[row.employee_id]["posted_days"] += 1
        stats[row.employee_id]["total_days"] += 1
        if row.status in WORK_DAY_STATUSES:
            stats[row.employee_id]["work_days"] += 1
        if row.status in VACATION_STATUSES:
            stats[row.employee_id]["vacation_days"] += 1
        if row.status in ABSENT_STATUSES:
            stats[row.employee_id]["absent_days"] += 1
    return stats


def _last_saved_range(rows):
    if not rows:
        return "", "", ""
    ordered = sorted(rows, key=lambda item: ((item.date or ""), item.id or 0), reverse=True)
    status = ordered[0].status or ""
    start = ordered[0].date or ""
    end = ordered[0].date or ""
    for item in ordered:
        if (item.status or "") != status:
            break
        start = item.date or start
    return start, end, status


class _PayrollDay:
    """يوم داخل شهر محاسبي طوله 30 يومًا، من غير يوم 31 ومن غير نقص فبراير."""

    def __init__(self, year, month, day):
        self.year = year
        self.month = month
        self.day = day

    def isoformat(self):
        return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"

    def __le__(self, other):
        return (self.year, self.month, self.day) <= (other.year, other.month, other.day)

    def next_day(self):
        day = self.day + 1
        month = self.month
        year = self.year
        if day > PAYROLL_MONTH_DAYS:
            day = 1
            month += 1
            if month > 12:
                month = 1
                year += 1
        return _PayrollDay(year, month, day)


def _parse_iso_date(value):
    raw = (value or "").strip()[:10]
    parts = raw.split("-")
    if len(parts) != 3:
        return None
    try:
        year, month, day = (int(parts[0]), int(parts[1]), int(parts[2]))
    except (TypeError, ValueError):
        return None
    if year < 1900 or not 1 <= month <= 12:
        return None
    if day > PAYROLL_MONTH_DAYS:
        day = PAYROLL_MONTH_DAYS
    if day < 1:
        return None
    return _PayrollDay(year, month, day)


def _dates_in_range(from_date, to_date, limit=62):
    start = _parse_iso_date(from_date)
    end = _parse_iso_date(to_date)
    if not start or not end:
        return []
    if not start <= end:
        start, end = end, start
    days = []
    current = start
    while current <= end and len(days) < limit:
        days.append(current.isoformat())
        current = current.next_day()
    return days


def _month_first_day(period_month):
    return f"{period_month}-01"


def _payroll_date_text(value, fallback):
    parsed = _parse_iso_date(value)
    if parsed is None:
        return fallback
    return parsed.isoformat()


def _build_attendance_sheet(employees, period_month):
    stats = _attendance_stats(period_month, include_drafts=True)
    grouped = defaultdict(list)
    rows = (
        EmployeeAttendance.query.filter(EmployeeAttendance.date.like(f"{period_month}%"))
        .order_by(EmployeeAttendance.date.desc(), EmployeeAttendance.id.desc())
        .all()
    )
    for row in rows:
        grouped[row.employee_id].append(row)
    month_from = _month_first_day(period_month)
    month_to = _month_last_day(period_month)
    sheet = []
    for employee in employees:
        emp_rows = grouped.get(employee.id) or []
        last = emp_rows[0] if emp_rows else None
        saved_from, saved_to, saved_status = _last_saved_range(emp_rows)
        counts = stats[employee.id]
        sheet.append({
            "employee": employee,
            "status": saved_status,
            "from_date": _payroll_date_text(saved_from, month_from),
            "to_date": _payroll_date_text(saved_to, month_to),
            "check_in": last.check_in if last else "",
            "check_out": last.check_out if last else "",
            "notes": last.notes if last else "",
            "work_days": counts["work_days"],
            "vacation_days": counts["vacation_days"],
            "absent_days": counts["absent_days"],
            "draft_days": counts["draft_days"],
            "posted_days": counts["posted_days"],
            "total_days": counts["total_days"],
            "record_status": "مسودة" if counts["draft_days"] else ("مرحل" if counts["posted_days"] else ""),
        })
    return sheet


def _employee_remaining(account_id, balances):
    if not account_id:
        return 0.0
    balance = as_float(balances.get(account_id, 0.0))
    return round(-balance if balance < 0 else 0.0, 2)


def _filter_date_range(query, column, from_date, to_date):
    if from_date:
        query = query.filter(column >= from_date)
    if to_date:
        query = query.filter(column <= to_date)
    return query


def _attendance_stats_for_rows(rows):
    stats = _empty_attendance_stats()
    by_status = defaultdict(int)
    for row in rows:
        is_draft = (getattr(row, "record_status", None) or "مرحل") == "مسودة"
        stats["total_days"] += 1
        if is_draft:
            stats["draft_days"] += 1
        else:
            stats["posted_days"] += 1
        if row.status in WORK_DAY_STATUSES:
            stats["work_days"] += 1
        if row.status in VACATION_STATUSES:
            stats["vacation_days"] += 1
        if row.status in ABSENT_STATUSES:
            stats["absent_days"] += 1
        by_status[row.status or "-"] += 1
    return stats, dict(sorted(by_status.items()))


def _build_employee_report(employee, from_date, to_date):
    from_date = (from_date or "").strip()[:10]
    to_date = (to_date or "").strip()[:10]
    account = get_or_create_employee_account(employee)
    balances = build_account_balances([account] if account else [])
    remaining = _employee_remaining(account.id if account else None, balances)
    attendance_query = _filter_date_range(
        EmployeeAttendance.query.filter_by(employee_id=employee.id),
        EmployeeAttendance.date,
        from_date,
        to_date,
    )
    attendance_rows = attendance_query.order_by(EmployeeAttendance.date.desc(), EmployeeAttendance.id.desc()).all()
    attendance_stats, attendance_by_status = _attendance_stats_for_rows(attendance_rows)

    slips_query = PayrollSlip.query.filter_by(employee_id=employee.id)
    if from_date:
        slips_query = slips_query.filter(PayrollSlip.period_month >= from_date[:7])
    if to_date:
        slips_query = slips_query.filter(PayrollSlip.period_month <= to_date[:7])
    payroll_slips = slips_query.order_by(PayrollSlip.period_month.desc(), PayrollSlip.id.desc()).all()

    payments_query = _filter_date_range(
        EmployeeSalaryPayment.query.filter_by(employee_id=employee.id),
        EmployeeSalaryPayment.date,
        from_date,
        to_date,
    )
    salary_payments = payments_query.order_by(EmployeeSalaryPayment.date.desc(), EmployeeSalaryPayment.id.desc()).all()

    statement = build_account_statement(account, from_date or None, to_date or None) if account else None
    payroll_net_total = round(sum(as_float(slip.net_salary) for slip in payroll_slips), 2)
    paid_total = round(sum(as_float(item.amount) for item in salary_payments), 2)
    return {
        "employee": employee,
        "account": account,
        "from_date": from_date,
        "to_date": to_date,
        "remaining": remaining,
        "attendance_rows": attendance_rows,
        "attendance_stats": attendance_stats,
        "attendance_by_status": attendance_by_status,
        "payroll_slips": payroll_slips,
        "salary_payments": salary_payments,
        "statement": statement,
        "payroll_net_total": payroll_net_total,
        "paid_total": paid_total,
    }


def _build_payroll_rows(period_month, employees, balances):
    """يبني صفوف كشف المرتبات لشهر معيّن، مستخدَمة في شاشة الموارد البشرية وفي كشف الطباعة."""
    slips = {slip.employee_id: slip for slip in PayrollSlip.query.filter_by(period_month=period_month).all()}
    stats = _attendance_stats(period_month)
    payroll_rows = []
    totals = {
        "basic_salary": 0.0,
        "daily_rate": 0.0,
        "work_days": 0.0,
        "earned_salary": 0.0,
        "transport": 0.0,
        "overtime": 0.0,
        "incentives": 0.0,
        "delay_deduction": 0.0,
        "permission_deduction": 0.0,
        "other_deductions": 0.0,
        "daily_deduction_days": 0.0,
        "daily_deduction_amount": 0.0,
        "advances": 0.0,
        "additions": 0.0,
        "deductions": 0.0,
        "net": 0.0,
        "remaining": 0.0,
    }
    for employee in employees:
        slip = slips.get(employee.id)
        try:
            account = get_or_create_employee_account(employee)
        except Exception:
            account = None
        remaining = _employee_remaining(account.id if account else None, balances)
        locked = bool(slip) and _payroll_period_locked(period_month, slip)
        raw_days = slip.work_days if slip else (stats[employee.id]["work_days"] or PAYROLL_MONTH_DAYS)
        work_days = raw_days if locked else _payable_work_days(raw_days)
        if slip and locked:
            basic = slip.basic_salary
            daily_rate = slip.daily_rate
            earned = slip.earned_salary
        else:
            basic = employee.basic_salary
            daily_rate = _default_daily_rate(basic)
            earned = _default_earned_salary(basic, work_days, daily_rate)
        transport = slip.transport if slip else 0
        overtime = slip.overtime if slip else 0
        incentives = slip.incentives if slip else 0
        advances = slip.advances if slip else 0
        other_deductions = slip.other_deductions if slip else 0
        delay_deduction = slip.delay_deduction if slip else 0
        permission_deduction = slip.permission_deduction if slip else 0
        daily_deduction_days = slip.daily_deduction_days if slip else 0
        daily_deduction_amount = slip.daily_deduction_amount if slip else _daily_deduction_amount(daily_deduction_days, daily_rate)
        deductions = (
            as_float(other_deductions)
            + as_float(delay_deduction)
            + as_float(permission_deduction)
            + as_float(daily_deduction_amount)
        )
        net = round(as_float(earned) + as_float(transport) + as_float(overtime) + as_float(incentives) - as_float(advances) - deductions, 2)
        row = {
            "employee": employee,
            "slip": slip,
            "account_id": account.id if account else None,
            "remaining": remaining,
            "work_days": work_days,
            "vacation_days": slip.vacation_days if slip else stats[employee.id]["vacation_days"],
            "basic_salary": basic,
            "daily_rate": daily_rate,
            "earned_salary": earned,
            "transport": transport,
            "overtime": overtime,
            "incentives": incentives,
            "delay_deduction": delay_deduction,
            "permission_deduction": permission_deduction,
            "other_deductions": other_deductions,
            "daily_deduction_days": daily_deduction_days,
            "daily_deduction_amount": daily_deduction_amount,
            "advances": advances,
            "notes": slip.notes if slip else "",
            "status": slip.status if slip else "مسودة",
            "net": slip.net_salary if slip and locked else net,
        }
        payroll_rows.append(row)
        for key in (
            "basic_salary", "daily_rate", "work_days", "earned_salary", "transport", "overtime", "incentives",
            "delay_deduction", "permission_deduction", "other_deductions",
            "daily_deduction_days", "daily_deduction_amount", "advances",
        ):
            totals[key] = totals.get(key, 0) + as_float(row[key])
        additions = (
            as_float(row["earned_salary"])
            + as_float(row["transport"])
            + as_float(row["overtime"])
            + as_float(row["incentives"])
        )
        deductions = (
            as_float(row["other_deductions"])
            + as_float(row["daily_deduction_amount"])
            + as_float(row["delay_deduction"])
            + as_float(row["permission_deduction"])
            + as_float(row["advances"])
        )
        totals["additions"] += additions
        totals["deductions"] += deductions
        totals["net"] += additions - deductions
        totals["remaining"] += remaining

    return payroll_rows, {key: round(value, 2) for key, value in totals.items()}


def register(app):
    @app.route("/employees", methods=["GET", "POST"])
    def employees():
        if request.method == "POST":
            name = (request.form.get("name") or "").strip()
            if not name:
                flash("يرجى إدخال اسم الموظف", "danger")
                return redirect(url_for("employees"))
            code = (request.form.get("code") or "").strip() or None
            if code:
                taken = employee_code_taken(code)
                if taken:
                    flash(
                        f"الكود {code} مسجّل على الموظف {taken.display_name}. غيّره أو اتركه فارغًا ليُكتب تلقائيًا.",
                        "danger",
                    )
                    return redirect(url_for("employees"))
            else:
                code = next_employee_code()
            blocked = registration_block_message(name, code)
            if blocked:
                flash(blocked, "danger")
                return redirect(url_for("employees"))
            tag = (request.form.get("tag") or "").strip() or "موظف"
            employee = Employee(
                name=name,
                code=code,
                tag=tag,
                job_title=(request.form.get("job_title") or "").strip() or tag,
                hometown=(request.form.get("hometown") or "").strip() or None,
                site=(request.form.get("site") or "").strip() or None,
                basic_salary=as_float(request.form.get("basic_salary")),
                contact_info=(request.form.get("contact_info") or "").strip() or None,
                notes=request.form.get("notes"),
                is_active=True,
            )
            db.session.add(employee)
            db.session.flush()
            get_or_create_employee_account(employee)
            adopt_chart_code(employee, "الموظفين", employee.name, Employee, "name")
            db.session.commit()
            flash(f"تم إضافة {employee.display_name} بالكود {employee.display_code} وحسابه في دليل الحسابات", "success")
            return redirect(url_for("employees"))

        items = Employee.query.order_by(Employee.name).all()
        accounts = ChartOfAccount.query.order_by(ChartOfAccount.code).all()
        balances = build_account_balances(accounts)
        account_ids = {}
        remaining = {}
        for item in items:
            try:
                found = find_employee_accounts(item)
                account = found[0] if found else None
            except Exception:
                account = None
            account_ids[item.id] = account.id if account else None
            remaining[item.id] = _employee_remaining(account_ids[item.id], balances)
        return render_template(
            "employees.html",
            items=items,
            tag_options=EMPLOYEE_TAG_OPTIONS,
            account_ids=account_ids,
            remaining=remaining,
            next_employee_code=next_employee_code(),
        )

    @app.route("/employees/<int:employee_id>/update", methods=["POST"])
    def update_employee(employee_id):
        item = Employee.query.get_or_404(employee_id)
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("يرجى إدخال اسم الموظف", "danger")
            return redirect(url_for("employees"))
        previous_code = (item.code or "").strip()
        previous_name = item.name
        submitted_code = (request.form.get("code") or "").strip()
        linked = find_account_by_person("الموظفين", previous_name)
        blocked = registration_block_message(
            name,
            submitted_code,
            old_name=previous_name,
            exclude_account_id=linked.id if linked else None,
            exclude_model=Employee,
            exclude_id=item.id,
        )
        if blocked:
            flash(blocked, "danger")
            return redirect(url_for("employees"))
        item.name = name
        if submitted_code:
            taken = employee_code_taken(submitted_code, exclude_id=item.id)
            if taken:
                flash(
                    f"الكود {submitted_code} مسجّل على الموظف {taken.display_name}. غيّره أو امسحه ليُكتب تلقائيًا.",
                    "danger",
                )
                return redirect(url_for("employees"))
            item.code = submitted_code
        else:
            item.code = next_employee_code(exclude_id=item.id)
        item.tag = (request.form.get("tag") or "").strip() or item.tag
        item.job_title = (request.form.get("job_title") or "").strip() or item.job_title
        item.hometown = (request.form.get("hometown") or "").strip() or None
        item.site = (request.form.get("site") or "").strip() or None
        item.basic_salary = as_float(request.form.get("basic_salary"))
        item.contact_info = (request.form.get("contact_info") or "").strip() or None
        item.notes = request.form.get("notes")
        item.is_active = request.form.get("is_active") == "on"
        rename_party_account(linked, f"موظف - {item.display_name}", Employee, "name", previous_name, item.id)
        get_or_create_employee_account(item)
        requested = submitted_code if submitted_code and submitted_code != previous_code else None
        code_status = adopt_chart_code(item, "الموظفين", item.name, Employee, "name", requested_code=requested)
        updated_months, locked_months = _sync_employee_salary_to_open_slips(item)
        db.session.commit()
        if code_status == "rejected":
            flash(f"الكود مستخدم على حساب تاني، والكود الظاهر هو {item.code}", "warning")
        if updated_months:
            months = " و".join(updated_months)
            flash(f"تم تحديث بيانات الموظف، والمرتب الجديد اتنقل على كشف {months}", "success")
        else:
            flash("تم تحديث بيانات الموظف واسم حسابه", "success")
        if locked_months:
            flash("شهور مقفولة محاسبًا اتسابت على المرتب القديم", "warning")
        return redirect(url_for("employees"))

    @app.route("/employees/<int:employee_id>/delete", methods=["POST"])
    def delete_employee(employee_id):
        from services.immutability import PARTY_DELETE_MESSAGE

        item = Employee.query.get_or_404(employee_id)
        name = item.display_name
        try:
            purge_employee_party(item)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash(PARTY_DELETE_MESSAGE, "danger")
            return redirect(url_for("employees"))
        flash(f"تم حذف الموظف {name} وحسابه وحركاته", "success")
        return redirect(url_for("employees"))

    @app.route("/hr", methods=["GET", "POST"])
    def hr_module():
        if request.method != "POST":
            sync_journal_related_accounts()
        period_month = _normalize_month(request.values.get("period_month"))
        posting_date = request.form.get("posting_date") or _month_last_day(period_month)
        employees = Employee.query.filter_by(is_active=True).order_by(Employee.name).all()
        if not employees:
            employees = Employee.query.order_by(Employee.name).all()
        accounts = ChartOfAccount.query.order_by(ChartOfAccount.code).all()
        treasury_accounts = filter_hidden_treasuries(
            [account for account in accounts if is_treasury_account(account)]
        )
        balances = build_account_balances(accounts)

        if request.method == "POST":
            action = (request.form.get("action") or "").strip()
            try:
                if action in {"attendance", "save_attendance", "post_attendance"}:
                    if action == "attendance":
                        return _save_attendance()
                    return _save_attendance_sheet(period_month, post=action == "post_attendance")
                if action in {"save_payroll", "post_payroll"}:
                    return _save_payroll(period_month, posting_date, post=action == "post_payroll")
                if action == "pay_salary":
                    return _save_salary_payment()
                if action == "pay_salaries":
                    return _save_salary_payments(period_month)
                if action == "delete_attendance_rows":
                    return _delete_attendance_rows(period_month)
            except PeriodClosedError as exc:
                flash(str(exc), "danger")
                return redirect(url_for("hr_module", period_month=period_month))
            flash("إجراء غير معروف", "danger")
            return redirect(url_for("hr_module", period_month=period_month))

        attendance_rows = (
            EmployeeAttendance.query.filter(EmployeeAttendance.date.like(f"{period_month}%"))
            .order_by(EmployeeAttendance.date.desc(), EmployeeAttendance.id.desc())
            .all()
        )
        _refresh_open_month_salary_from_employees(period_month, employees)
        payroll_rows, totals = _build_payroll_rows(period_month, employees, balances)

        salary_expense = next((account for account in accounts if account.code == "EXP-SAL"), None)
        salary_expense_balance = as_float(balances.get(salary_expense.id, 0.0)) if salary_expense else 0.0
        payments = (
            EmployeeSalaryPayment.query.filter(or_(
                EmployeeSalaryPayment.period_month == period_month,
                and_(
                    EmployeeSalaryPayment.period_month.is_(None),
                    EmployeeSalaryPayment.date.like(f"{period_month}%"),
                ),
            ))
            .order_by(EmployeeSalaryPayment.id.desc())
            .all()
        )
        paid_by_employee = defaultdict(float)
        for item in EmployeeSalaryPayment.query.filter_by(period_month=period_month).all():
            paid_by_employee[item.employee_id] += as_float(item.amount)
        pay_rows = []
        for row in payroll_rows:
            slip = row["slip"]
            if not slip:
                continue
            net = round(as_float(row["net"]), 2)
            paid = round(paid_by_employee.get(row["employee"].id, 0.0), 2)
            left = round(net - paid, 2)
            pay_rows.append({
                "employee": row["employee"],
                "status": slip.status,
                "net": net,
                "paid": paid,
                "remaining": left,
                "payable": slip.status == "مرحل" and left > 0,
            })
        posted_rows = [item for item in pay_rows if item["status"] == "مرحل"]
        pay_totals = {
            "posted_net": round(sum(item["net"] for item in posted_rows), 2),
            "posted_count": len(posted_rows),
            "paid": round(sum(item["paid"] for item in posted_rows), 2),
            "remaining": round(sum(item["remaining"] for item in posted_rows), 2),
            "draft_net": round(sum(item["net"] for item in pay_rows if item["status"] != "مرحل"), 2),
            "draft_count": len(pay_rows) - len(posted_rows),
            "sheet_net": totals.get("net", 0.0),
        }
        return render_template(
            "hr.html",
            period_month=period_month,
            posting_date=_month_last_day(period_month),
            today_date=date.today().isoformat(),
            attendance_from=_month_first_day(period_month),
            attendance_to=_month_last_day(period_month),
            employees=employees,
            attendance_rows=attendance_rows,
            attendance_sheet=_build_attendance_sheet(employees, period_month),
            attendance_statuses=ATTENDANCE_STATUSES,
            payroll_rows=payroll_rows,
            totals=totals,
            treasury_accounts=treasury_accounts,
            payments=payments,
            pay_rows=pay_rows,
            pay_totals=pay_totals,
            salary_expense=salary_expense,
            salary_expense_balance=round(salary_expense_balance, 2),
            tag_options=EMPLOYEE_TAG_OPTIONS,
            active_tab=request.values.get("tab") or "attendance",
        )

    @app.route("/hr/payroll/<int:slip_id>/print")
    def print_payslip(slip_id):
        slip = PayrollSlip.query.get_or_404(slip_id)
        employee = slip.employee
        if employee and not _payroll_period_locked(slip.period_month, slip):
            if as_float(slip.basic_salary) != as_float(employee.basic_salary):
                _apply_employee_basic_to_slip(slip, employee)
                db.session.commit()
        payslip_date = slip.date or _month_last_day(slip.period_month)
        entitlements = [
            ("الراتب", slip.earned_salary_value),
            ("مواصلات", as_float(slip.transport)),
            ("الاضافى", as_float(slip.overtime)),
            ("منح", as_float(slip.incentives)),
        ]
        deductions = [
            ("سلف", as_float(slip.advances)),
            ("خصم باليومية", as_float(slip.daily_deduction_amount)),
            ("خصم عام", as_float(slip.other_deductions) + as_float(slip.delay_deduction) + as_float(slip.permission_deduction)),
        ]
        return render_template(
            "print_payslip.html",
            slip=slip,
            employee=employee,
            payslip_date=payslip_date,
            entitlements=entitlements,
            deductions=deductions,
            entitlements_total=slip.additions_total,
            deductions_total=slip.deductions_total,
            **_hr_print_meta(f"قسيمة الراتب الشهرى · شهر {_sheet_month_label(slip.period_month)}"),
        )

    @app.route("/hr/payroll/print")
    def print_payroll_sheet():
        period_month = _normalize_month(request.args.get("period_month"))
        employees = Employee.query.filter_by(is_active=True).order_by(Employee.name).all()
        if not employees:
            employees = Employee.query.order_by(Employee.name).all()
        accounts = ChartOfAccount.query.order_by(ChartOfAccount.code).all()
        balances = build_account_balances(accounts)
        _refresh_open_month_salary_from_employees(period_month, employees)
        payroll_rows, totals = _build_payroll_rows(period_month, employees, balances)
        return render_template(
            "print_payroll_sheet.html",
            period_month=period_month,
            payroll_rows=payroll_rows,
            totals=totals,
            **_hr_print_meta(f"كشف المرتبات شهر {_sheet_month_label(period_month)}"),
        )

    @app.route("/hr/attendance/print")
    def print_attendance_sheet():
        period_month = _normalize_month(request.args.get("period_month"))
        employees = Employee.query.filter_by(is_active=True).order_by(Employee.name).all()
        if not employees:
            employees = Employee.query.order_by(Employee.name).all()
        attendance_rows = (
            EmployeeAttendance.query.filter(EmployeeAttendance.date.like(f"{period_month}%"))
            .order_by(EmployeeAttendance.date, EmployeeAttendance.id)
            .all()
        )
        return render_template(
            "print_attendance.html",
            period_month=period_month,
            attendance_sheet=_build_attendance_sheet(employees, period_month),
            attendance_rows=attendance_rows,
            **_hr_print_meta(f"كشف الحضور والانصراف شهر {_sheet_month_label(period_month)}"),
        )

    def _employee_report_period():
        from_date = (request.args.get("from_date") or "").strip()[:10]
        to_date = (request.args.get("to_date") or "").strip()[:10]
        if not from_date and not to_date:
            month = _current_month()
            from_date = _month_first_day(month)
            to_date = _month_last_day(month)
        return from_date, to_date

    @app.route("/employees/<int:employee_id>/report")
    def employee_report(employee_id):
        employee = Employee.query.get_or_404(employee_id)
        from_date, to_date = _employee_report_period()
        report = _build_employee_report(employee, from_date, to_date)
        return render_template("employee_report.html", **report)

    @app.route("/employees/<int:employee_id>/report/print")
    def print_employee_report(employee_id):
        employee = Employee.query.get_or_404(employee_id)
        from_date, to_date = _employee_report_period()
        report = _build_employee_report(employee, from_date, to_date)
        report.update(_hr_print_meta(f"تقرير الموظف {employee.display_name}"))
        return render_template("print_employee_report.html", **report)

    @app.route("/hr/attendance/<int:row_id>/update", methods=["POST"])
    def update_attendance(row_id):
        row = EmployeeAttendance.query.get_or_404(row_id)
        row.date = request.form.get("date") or row.date
        row.status = request.form.get("status") or row.status
        if row.status not in ATTENDANCE_STATUSES:
            row.status = "حضور"
        row.check_in = (request.form.get("check_in") or "").strip() or None
        row.check_out = (request.form.get("check_out") or "").strip() or None
        row.delay_minutes = as_float(request.form.get("delay_minutes"))
        row.permission_hours = as_float(request.form.get("permission_hours"))
        row.notes = request.form.get("notes")
        if request.form.get("record_status") in {"مسودة", "مرحل"}:
            row.record_status = request.form.get("record_status")
        db.session.commit()
        flash("تم تعديل سجل الحضور", "success")
        return redirect(url_for("hr_module", period_month=_normalize_month(row.date), tab="attendance"))

    @app.route("/hr/attendance/<int:row_id>/delete", methods=["POST"])
    def delete_attendance(row_id):
        row = EmployeeAttendance.query.get_or_404(row_id)
        period_month = _normalize_month(row.date)
        db.session.delete(row)
        db.session.commit()
        flash("تم حذف سجل الحضور", "success")
        return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))

    @app.route("/hr/payroll/<int:slip_id>/update", methods=["POST"])
    def update_payroll_slip(slip_id):
        slip = PayrollSlip.query.get_or_404(slip_id)
        posting_date = request.form.get("date") or slip.date or date.today().isoformat()
        try:
            assert_period_open(slip.date)
            assert_period_open(posting_date)
        except PeriodClosedError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("hr_module", period_month=slip.period_month))
        _apply_payroll_fields(slip, request.form)
        slip.date = posting_date
        slip.status = "مرحل" if request.form.get("post") == "1" else (request.form.get("status") or slip.status or "مسودة")
        db.session.flush()
        sync_payroll_slip_journal(slip)
        flash("تم تحديث كشف المرتب والقيد على مصروف المرتبات وحساب الموظف", "success")
        return redirect(url_for("hr_module", period_month=slip.period_month))

    @app.route("/hr/salary-payments/<int:payment_id>/update", methods=["POST"])
    def update_employee_salary_payment(payment_id):
        payment = EmployeeSalaryPayment.query.get_or_404(payment_id)
        if posted_source_journal(payment):
            flash(JOURNAL_SOURCED_LOCK_MESSAGE, "danger")
            return redirect(url_for("hr_module", period_month=_normalize_month(payment.date)))
        amount = as_float(request.form.get("amount"))
        if amount <= 0:
            flash("يرجى إدخال مبلغ أكبر من صفر", "danger")
            return redirect(url_for("hr_module"))
        method = normalize_payment_method(request.form.get("payment_method") or payment.payment_method)
        pay_date = request.form.get("date") or payment.date or date.today().isoformat()
        try:
            assert_period_open(payment.date)
            assert_period_open(pay_date)
        except PeriodClosedError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))
        payment.date = pay_date
        employee_id = as_int(request.form.get("employee_id"))
        if employee_id:
            payment.employee_id = employee_id
        payment.amount = amount
        payment.payment_method = method
        payment.treasury_account_id = as_int(request.form.get("treasury_account_id")) or payment.treasury_account_id
        if payment.treasury_account_id and not user_can_see_account(payment.treasury_account_id):
            flash("ليست لديك صلاحية استخدام هذه الخزنة", "danger")
            return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))
        payment.reference = (request.form.get("reference") or "").strip() or None
        if request.form.get("notes") is not None and "JRN-SRC:" not in (payment.notes or ""):
            payment.notes = request.form.get("notes")
        db.session.flush()
        sync_employee_salary_payment_journal(payment)
        flash("تم تعديل صرف المرتب على الخزنة وحساب الموظف معًا", "success")
        return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))


def _payroll_days_from_attendance(counts):
    absent = as_float(counts.get("absent_days"))
    present = as_float(counts.get("work_days"))
    if absent > 0:
        return min(PAYROLL_MONTH_DAYS, max(0.0, PAYROLL_MONTH_DAYS - absent))
    return _payable_work_days(present)


def _safe_posting_date(period_month, posting_date):
    parsed = _parse_iso_date(posting_date)
    last = _month_last_day(period_month)
    if parsed is None:
        return last
    if parsed.isoformat()[:7] != period_month:
        return last
    return parsed.isoformat()


def _apply_payroll_fields(slip, form, prefix=""):
    slip.work_days = _payable_work_days(form.get(f"{prefix}work_days"))
    slip.vacation_days = as_float(form.get(f"{prefix}vacation_days"))
    slip.basic_salary = as_float(form.get(f"{prefix}basic_salary"))
    _apply_attendance_salary(slip)
    slip.transport = as_float(form.get(f"{prefix}transport"))
    slip.overtime = as_float(form.get(f"{prefix}overtime"))
    slip.incentives = as_float(form.get(f"{prefix}incentives"))
    slip.delay_deduction = as_float(form.get(f"{prefix}delay_deduction"))
    slip.permission_deduction = as_float(form.get(f"{prefix}permission_deduction"))
    slip.other_deductions = as_float(form.get(f"{prefix}other_deductions"))
    slip.daily_deduction_days = as_float(form.get(f"{prefix}daily_deduction_days"))
    slip.advances = as_float(form.get(f"{prefix}advances"))
    if form.get(f"{prefix}notes") is not None:
        slip.notes = form.get(f"{prefix}notes")


def _upsert_attendance_day(employee_id, row_date, status, check_in, check_out, notes, record_status):
    existing = EmployeeAttendance.query.filter_by(employee_id=employee_id, date=row_date).first()
    row = existing or EmployeeAttendance(employee_id=employee_id, date=row_date)
    row.status = status
    row.check_in = check_in
    row.check_out = check_out
    row.notes = notes
    row.record_status = record_status
    if existing is None:
        db.session.add(row)
    return row


def _apply_attendance_to_payroll(period_month, employee_ids=None):
    stats = _attendance_stats(period_month)
    employees = Employee.query.filter_by(is_active=True).all() or Employee.query.all()
    if employee_ids is not None:
        employees = [item for item in employees if item.id in set(employee_ids)]
    posting_date = _month_last_day(period_month)
    updated = 0
    for employee in employees:
        counts = stats[employee.id]
        work_days = counts["work_days"]
        vacation_days = counts["vacation_days"]
        absent_days = counts["absent_days"]
        if work_days <= 0 and vacation_days <= 0 and absent_days <= 0:
            continue
        slip = PayrollSlip.query.filter_by(employee_id=employee.id, period_month=period_month).first()
        if slip is None:
            slip = PayrollSlip(
                employee_id=employee.id,
                period_month=period_month,
                date=posting_date,
                basic_salary=employee.basic_salary or 0,
                status="مسودة",
            )
            db.session.add(slip)
            db.session.flush()
        slip.work_days = _payroll_days_from_attendance(counts)
        slip.vacation_days = vacation_days
        if slip.status != "مرحل" or not slip.basic_salary:
            slip.basic_salary = employee.basic_salary or 0
        _apply_attendance_salary(slip)
        if slip.status == "مرحل":
            sync_payroll_slip_journal(slip)
        updated += 1
    return updated


def _save_attendance():
    employee_id = as_int(request.form.get("employee_id"))
    row_date = request.form.get("date") or date.today().isoformat()
    if not employee_id:
        flash("يرجى اختيار الموظف", "danger")
        return redirect(url_for("hr_module", period_month=_normalize_month(row_date), tab="attendance"))
    assert_period_open(row_date)
    status = request.form.get("status") or "حضور"
    if status not in ATTENDANCE_STATUSES:
        status = "حضور"
    try:
        _upsert_attendance_day(
            employee_id,
            row_date,
            status,
            (request.form.get("check_in") or "").strip() or None,
            (request.form.get("check_out") or "").strip() or None,
            request.form.get("notes"),
            "مرحل",
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("يوجد سجل حضور لنفس الموظف في هذا اليوم", "danger")
        return redirect(url_for("hr_module", period_month=_normalize_month(row_date), tab="attendance"))
    flash("تم حفظ سجل الحضور والانصراف", "success")
    return redirect(url_for("hr_module", period_month=_normalize_month(row_date), tab="attendance"))


def _delete_attendance_rows(period_month):
    row_ids = [as_int(value) for value in request.form.getlist("att_row_id") if as_int(value)]
    if not row_ids:
        flash("اختر يومًا واحدًا على الأقل من السجل للحذف", "warning")
        return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))
    deleted = 0
    for row in EmployeeAttendance.query.filter(EmployeeAttendance.id.in_(row_ids)).all():
        assert_period_open(row.date)
        db.session.delete(row)
        deleted += 1
    db.session.commit()
    flash(f"تم حذف {deleted} يوم من سجل الحضور", "success")
    return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))


def _save_attendance_sheet(period_month, post=False):
    employee_ids = request.form.getlist("att_employee_id")
    if not employee_ids:
        flash("لا يوجد موظفون لتسجيل الحضور", "danger")
        return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))
    selected_ids = _selected_ids("att_selected", "att_employee_id")
    if not selected_ids:
        flash(HR_SELECTION_ERROR, "danger")
        return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))

    default_from = request.form.get("attendance_from") or _month_first_day(period_month)
    default_to = request.form.get("attendance_to") or _month_last_day(period_month)
    record_status = "مرحل" if post else "مسودة"
    saved_days = 0
    skipped = 0

    def field(name, index):
        values = request.form.getlist(name)
        return values[index] if index < len(values) else ""

    for index, raw_id in enumerate(employee_ids):
        employee_id = as_int(raw_id)
        if not employee_id:
            continue
        if employee_id not in selected_ids:
            continue
        status = (field("att_status", index) or "").strip()
        if not status:
            skipped += 1
            continue
        if status not in ATTENDANCE_STATUSES:
            flash(f"حالة غير معروفة في صف الموظف رقم {index + 1}", "danger")
            return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))
        from_date = (field("att_from", index) or "").strip() or default_from
        to_date = (field("att_to", index) or "").strip() or default_to
        days = _dates_in_range(from_date, to_date)
        if not days:
            flash(f"يرجى إدخال فترة صحيحة من-إلى في الصف رقم {index + 1}", "danger")
            return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))
        for day in days:
            assert_period_open(day)
        check_in = (field("att_check_in", index) or "").strip() or None
        check_out = (field("att_check_out", index) or "").strip() or None
        notes = (field("att_notes", index) or "").strip() or None
        for day in days:
            _upsert_attendance_day(employee_id, day, status, check_in, check_out, notes, record_status)
            saved_days += 1

    if saved_days == 0 and skipped and not post:
        flash(
            "لم يُحفظ شيء. اختر الحالة لكل موظف (أو استخدم تطبيق حالة على الكل) ثم حدّد الفترة من-إلى.",
            "warning",
        )
        return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))

    payroll_updated = 0
    posted_existing = 0
    if post:
        db.session.flush()
        drafts_query = EmployeeAttendance.query.filter(
            EmployeeAttendance.date.like(f"{period_month}%"),
            EmployeeAttendance.record_status == "مسودة",
        )
        drafts_query = drafts_query.filter(EmployeeAttendance.employee_id.in_(selected_ids))
        for row in drafts_query.all():
            row.record_status = "مرحل"
            posted_existing += 1
        db.session.flush()
        payroll_updated = _apply_attendance_to_payroll(period_month, selected_ids)
    try:
        db.session.commit()
    except PeriodClosedError:
        db.session.rollback()
        raise
    except Exception:
        db.session.rollback()
        logger.exception("attendance save failed period=%s post=%s", period_month, post)
        flash("تعذر حفظ كشف الحضور. راجع البيانات وحاول مرة أخرى.", "danger")
        return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))
    if post:
        flash(
            f"تم ترحيل {saved_days + posted_existing} يوم حضور وتحديث {payroll_updated} كشف مرتب بأيام العمل الفعلية.",
            "success",
        )
    else:
        flash(
            f"تم حفظ {saved_days} يوم حضور كمسودة. الأرقام على يسار الكشف محدّثة، والترحيل في آخر الشهر يسمّع في كشف المرتبات.",
            "success",
        )
    return redirect(url_for("hr_module", period_month=period_month, tab="attendance"))


def _save_payroll(period_month, posting_date, post=False):
    posting_date = _safe_posting_date(period_month, posting_date)
    selected_ids = _selected_ids("payroll_selected", "employee_id")
    if not selected_ids:
        flash(HR_SELECTION_ERROR, "danger")
        return redirect(url_for("hr_module", period_month=period_month, tab="payroll"))
    if post:
        assert_period_open(posting_date)
    employee_ids = request.form.getlist("employee_id")
    employees = {
        item.id: item
        for item in Employee.query.filter(Employee.id.in_(selected_ids)).all()
    }
    slips = {
        item.employee_id: item
        for item in PayrollSlip.query.filter(
            PayrollSlip.period_month == period_month,
            PayrollSlip.employee_id.in_(selected_ids),
        ).all()
    }
    saved = 0
    posted = 0
    try:
        for index, raw_id in enumerate(employee_ids):
            employee_id = as_int(raw_id)
            if not employee_id or employee_id not in selected_ids:
                continue
            employee = employees.get(employee_id)
            if employee is None:
                continue
            get_or_create_employee_account(employee)
            slip = slips.get(employee_id)
            if slip is None:
                slip = PayrollSlip(employee_id=employee_id, period_month=period_month)
                db.session.add(slip)
                db.session.flush()
                slips[employee_id] = slip

            def field(name):
                values = request.form.getlist(name)
                return values[index] if index < len(values) else ""

            slip.date = posting_date
            slip.work_days = _payable_work_days(field("work_days"))
            slip.vacation_days = as_float(field("vacation_days"))
            slip.basic_salary = as_float(field("basic_salary"))
            _apply_attendance_salary(slip)
            slip.transport = as_float(field("transport"))
            slip.overtime = as_float(field("overtime"))
            slip.incentives = as_float(field("incentives"))
            slip.delay_deduction = as_float(field("delay_deduction"))
            slip.permission_deduction = as_float(field("permission_deduction"))
            slip.other_deductions = as_float(field("other_deductions"))
            slip.daily_deduction_days = as_float(field("daily_deduction_days"))
            slip.advances = as_float(field("advances"))
            notes_values = request.form.getlist("payroll_notes")
            slip.notes = notes_values[index] if index < len(notes_values) else slip.notes
            slip.status = "مرحل" if post else "مسودة"
            saved += 1
            if post and as_float(slip.net_salary) > 0:
                posted += 1
        db.session.flush()
        for employee_id in selected_ids:
            slip = slips.get(employee_id)
            if slip is None:
                continue
            sync_payroll_slip_journal(slip, commit=False, check_period=bool(post))
        db.session.commit()
    except PeriodClosedError:
        db.session.rollback()
        raise
    except IntegrityError:
        db.session.rollback()
        logger.exception("payroll integrity error period=%s post=%s", period_month, post)
        flash("تعذر حفظ كشف المرتبات بسبب تكرار أو قيد متعارض. راجع الكشف وحاول مرة أخرى.", "danger")
        return redirect(url_for("hr_module", period_month=period_month, tab="payroll"))
    except Exception:
        db.session.rollback()
        logger.exception("payroll save failed period=%s post=%s", period_month, post)
        flash("تعذر حفظ كشف المرتبات. راجع البيانات وحاول مرة أخرى.", "danger")
        return redirect(url_for("hr_module", period_month=period_month, tab="payroll"))
    if post:
        flash(
            f"تم ترحيل {posted} مرتب إلى مصروف المرتبات (Basic Salary). "
            "حساب الموظف أصبح دائنًا بصافي المرتب، والصرف من الخزنة يتم لاحقًا دون المساس بالمصروف.",
            "success",
        )
    else:
        flash(f"تم حفظ {saved} كشف مرتب، والبنود ظهرت على حساب كل موظف", "success")
    return redirect(url_for("hr_module", period_month=period_month, tab="payroll"))


def _save_salary_payments(period_month):
    """صرف مرتبات شهر لمجموعة موظفين مرة واحدة، بناءً على كشف المرتبات المرحّل.

    كل صرف: مدين حساب الموظف / دائن الخزنة المختارة (نفس قيد الصرف الفردي)، ومصروف المرتبات ما بيتأثرش.
    """
    back = redirect(url_for("hr_module", period_month=period_month, tab="pay"))
    selected = {as_int(value) for value in request.form.getlist("pay_selected") if as_int(value)}
    if not selected:
        flash("علّم على موظف واحد على الأقل لصرف مرتبه.", "danger")
        return back
    treasury_id = as_int(request.form.get("treasury_account_id"))
    treasury = ChartOfAccount.query.get(treasury_id) if treasury_id else None
    if not treasury or not is_treasury_account(treasury):
        flash("اختر الخزنة اللي هيتصرف منها المرتب.", "danger")
        return back
    if not user_can_see_account(treasury.id):
        flash("ليست لديك صلاحية استخدام هذه الخزنة", "danger")
        return back
    method = normalize_payment_method(request.form.get("payment_method"))
    reference = (request.form.get("reference") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or f"مرتب شهر {period_month}"
    pay_date = date.today().isoformat()
    assert_period_open(pay_date)

    employees = Employee.query.filter_by(is_active=True).order_by(Employee.name).all()
    if not employees:
        employees = Employee.query.order_by(Employee.name).all()
    rows, _totals = _build_payroll_rows(period_month, employees, build_account_balances())
    by_employee = {row["employee"].id: row for row in rows if row["slip"]}
    paid_before = defaultdict(float)
    for item in EmployeeSalaryPayment.query.filter_by(period_month=period_month).all():
        paid_before[item.employee_id] += as_float(item.amount)

    plan, skipped = [], []
    for employee_id in sorted(selected):
        row = by_employee.get(employee_id)
        name = row["employee"].display_name if row else str(employee_id)
        amount = round(as_float(request.form.get(f"pay_amount_{employee_id}")), 2)
        if not row or row["slip"].status != "مرحل":
            skipped.append(f"{name} (كشفه غير مرحّل)")
        elif amount <= 0:
            skipped.append(f"{name} (المبلغ صفر)")
        elif round(as_float(row["net"]) - paid_before.get(employee_id, 0.0), 2) <= 0:
            skipped.append(f"{name} (مرتبه مصروف بالكامل)")
        else:
            plan.append((employee_id, amount))
    if not plan:
        flash("ما اتصرفش حاجة: " + "، ".join(skipped), "danger")
        return back

    total = 0.0
    for employee_id, amount in plan:
        payment = EmployeeSalaryPayment(
            employee_id=employee_id,
            date=pay_date,
            amount=amount,
            payment_method=method,
            treasury_account_id=treasury.id,
            period_month=period_month,
            reference=reference,
            notes=notes,
        )
        db.session.add(payment)
        try:
            persist_synced(lambda payment=payment: sync_employee_salary_payment_journal(payment))
        except Exception:
            db.session.rollback()
            raise
        total += amount
    message = f"تم صرف مرتب شهر {period_month} لـ {len(plan)} موظف بإجمالي {total:,.2f} من {treasury.name}"
    if skipped:
        message += " — واتخطّينا: " + "، ".join(skipped)
    flash(message, "success" if not skipped else "warning")
    return back


def _save_salary_payment():
    employee_id = as_int(request.form.get("employee_id"))
    amount = as_float(request.form.get("amount"))
    pay_date = request.form.get("date") or date.today().isoformat()
    if not employee_id:
        flash("يرجى اختيار الموظف", "danger")
        return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))
    if amount <= 0:
        flash("يرجى إدخال مبلغ أكبر من صفر", "danger")
        return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))
    assert_period_open(pay_date)
    method = normalize_payment_method(request.form.get("payment_method"))
    payment = EmployeeSalaryPayment(
        employee_id=employee_id,
        date=pay_date,
        amount=amount,
        payment_method=method,
        treasury_account_id=as_int(request.form.get("treasury_account_id")),
        reference=(request.form.get("reference") or "").strip() or None,
        notes=request.form.get("notes"),
    )
    if payment.treasury_account_id and not user_can_see_account(payment.treasury_account_id):
        flash("ليست لديك صلاحية استخدام هذه الخزنة", "danger")
        return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))
    db.session.add(payment)
    persist_synced(lambda: sync_employee_salary_payment_journal(payment))
    flash("تم صرف المرتب من الخزنة على حساب الموظف دون المساس بمصروف المرتبات", "success")
    return redirect(url_for("hr_module", period_month=_normalize_month(pay_date)))
