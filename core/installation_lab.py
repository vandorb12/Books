"""Synthetic work for the native launcher's one-time blank installation."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .invoices import add_allocation, create_draft
from .models import (Business, Client, EffectiveRate, Engagement, FinancialAccount,
                     Invoice, Service, WorkWeek, WORK_WEEK_NEEDS_CONFIRMATION)
from .workweeks import confirm_week


@transaction.atomic
def populate_blank_lab():
    # Leave the owner and Business absent. Both must be created by normal pairing.
    if any(model.objects.exists() for model in
           (get_user_model(), Business, Client, Service, Engagement, WorkWeek, Invoice, FinancialAccount)):
        raise ValueError("Lab data requires an empty, unpaired installation.")
    today = timezone.localdate()
    monday = today - timedelta(days=today.weekday())
    client = Client.objects.create(name="LAB - Example Client")
    service = Service.objects.create(name="LAB - IT support")
    first = monday - timedelta(weeks=3)
    engagement = Engagement.objects.create(client=client, service=service,
                                           description=service.name, first_expected_week_start=first)
    EffectiveRate.objects.create(engagement=engagement, effective_from=first, hourly_cents=10000)
    FinancialAccount.objects.create(name="LAB - Checking", account_type="bank", ownership="business")
    for index in range(3):
        start = first + timedelta(weeks=index)
        week = WorkWeek.objects.create(engagement=engagement, service_start_date=start,
                                       service_end_date=start + timedelta(days=6),
                                       baseline_hours=40, status=WORK_WEEK_NEEDS_CONFIRMATION)
        if index < 2:
            confirm_week(week, actor="lab-installer")
        if index == 0:
            add_allocation(create_draft(client), week)
