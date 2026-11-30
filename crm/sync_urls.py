from django.urls import path

from crm import sync_api

urlpatterns = [
    path('ping/', sync_api.ping, name='profit_sync_ping'),
    path('lead/', sync_api.lead_upsert, name='profit_sync_lead'),
    path('followup/', sync_api.followup_upsert, name='profit_sync_followup'),
]
