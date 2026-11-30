"""Endpoints the ProFit super admin Gym CRM calls. Authenticated with the shared CRM_SYNC_TOKEN."""
import hmac
import json
from functools import wraps

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from crm import profit_sync


def sync_endpoint(view):
    @csrf_exempt
    @require_POST
    @wraps(view)
    def wrapper(request):
        token = profit_sync.sync_token()
        if not token:
            return JsonResponse({'error': 'CRM sync is not configured on ByteBoot Day.'}, status=503)
        sent = (request.headers.get('X-CRM-Sync-Token')
                or request.headers.get('Authorization', '').removeprefix('Bearer ')).strip()
        if not hmac.compare_digest(sent.encode(), token.encode()):
            return JsonResponse({'error': 'Invalid sync token.'}, status=401)
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'error': 'Body must be JSON.'}, status=400)
        try:
            return view(request, data)
        except profit_sync.SyncError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    return wrapper


@sync_endpoint
def ping(request, data):
    return JsonResponse({'ok': True, 'app': 'byteboot_day'})


@sync_endpoint
def lead_upsert(request, data):
    lead = profit_sync.apply_lead_payload(data)
    return JsonResponse({'ok': True, 'lead_number': lead.lead_number})


@sync_endpoint
def followup_upsert(request, data):
    followup = profit_sync.apply_followup_payload(data)
    return JsonResponse({'ok': True, 'uid': str(followup.profit_sync_uid)})
