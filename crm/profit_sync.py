"""
Two-way sync between ByteBoot Day leads tagged "Sync to ProFit Gym" and the
ProFit super admin Gym CRM.

Leads are matched by ``Lead.profit_sync_uid``. Each side pushes its changes:

    POST {PROFIT_CRM_URL}/crm-sync/lead/                     lead upsert
    POST {PROFIT_CRM_URL}/crm-sync/followup/                 follow-up upsert
    POST {PROFIT_CRM_URL}/crm-sync/leads/<uid>/start-trial/  create the gym on trial
    POST {PROFIT_CRM_URL}/crm-sync/leads/<uid>/convert/      create/activate the gym

ProFit owns gyms, so trials and conversions always run there; this side
applies the result. Inbound updates never push back, so changes don't loop.
A failed push leaves ``profit_needs_sync=True``; ``manage.py crm_profit_sync_push``
retries.

Settings (environment):
    PROFIT_CRM_URL            e.g. https://api.profit.example   (no trailing slash)
    CRM_SYNC_TOKEN            shared secret, the same value in both apps
    PROFIT_SYNC_COMPANY_CODE  company that receives leads created in ProFit (default: first active)
"""
import json
import logging
import os
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from crm.models import Lead, LeadFollowup

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 15  # trial/convert create a gym remotely
SERVICE_LABEL = 'ProFit Gym'
ACTION_ONLY_STATUSES = ('TRIAL', 'WON')


def _config():
    from crm.models import ProfitSyncConfig
    try:
        return ProfitSyncConfig.load()
    except Exception:  # table missing before migrate
        return None


def remote_url():
    """Saved settings first (CRM > ProFit sync settings), then the environment."""
    config = _config()
    if config and config.pk and not config.enabled:
        return ''
    url = (config.profit_url if config else '') or os.environ.get('PROFIT_CRM_URL', '')
    return url.strip().rstrip('/')


def sync_token():
    config = _config()
    return ((config.token if config else '') or os.environ.get('CRM_SYNC_TOKEN', '')).strip()


def is_configured():
    return bool(remote_url() and sync_token())


def test_connection():
    """Returns (ok, message) after calling ProFit's ping endpoint with the token."""
    if not is_configured():
        return False, 'Enter the ProFit address and token first.'
    try:
        _post('ping/', {})
    except SyncError as exc:
        return False, str(exc)
    return True, 'Connected to ProFit.'


class SyncError(Exception):
    pass


def gym_crm_enabled(company):
    """Gym CRM is switched on per company in Company Settings. Other companies see no gym options."""
    return bool(company and company.get_config('gym_crm_enabled', False))


def set_gym_crm_enabled(company, enabled):
    config = company.config if isinstance(company.config, dict) else {}
    config['gym_crm_enabled'] = bool(enabled)
    company.config = config
    company.save(update_fields=['config', 'updated_at'])


# ---------------------------------------------------------------- status rules

def manual_status_allowed(lead, new_status):
    """Whether a status may be set by hand (edit form, follow-up, bulk action).

    TRIAL means a gym exists on trial, so it only comes from Start Trial.
    For ProFit leads WON means a gym was converted, so it only comes from
    Convert, and a converted lead's stage is locked.
    """
    if not new_status or new_status == lead.status:
        return True
    if new_status == 'TRIAL':
        return False
    if lead.sync_to_profit and (new_status == 'WON' or lead.status == 'WON'):
        return False
    return True


def manual_status_choices(lead=None):
    profit = lead is not None and lead.sync_to_profit
    current = lead.status if lead is not None else None
    if profit and current == 'WON':
        return [c for c in Lead.STATUS_CHOICES if c[0] == 'WON']
    return [
        c for c in Lead.STATUS_CHOICES
        if c[0] == current or (c[0] != 'TRIAL' and not (profit and c[0] == 'WON'))
    ]


def sync_user():
    """Owner for follow-ups that arrive from ProFit (LeadFollowup.staff is required)."""
    user, created = User.objects.get_or_create(
        username='profit-sync',
        defaults={'first_name': 'ProFit', 'last_name': 'Super Admin', 'is_active': False},
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=['password'])
    return user


# ---------------------------------------------------------------- payloads

def _iso(value):
    return value.isoformat() if value else None


def _dt(value):
    if not value:
        return None
    parsed = parse_datetime(value) if isinstance(value, str) else value
    if isinstance(parsed, datetime) and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def lead_payload(lead):
    return {
        'uid': str(lead.profit_sync_uid),
        'name': lead.company_name,
        'contact_person': lead.contact_person,
        'phone': lead.phone,
        'email': lead.email,
        'address': lead.address,
        'source': lead.source,
        'priority': lead.priority,
        'status': lead.status,
        'estimated_value': str(lead.estimated_value),
        'notes': lead.notes,
        'lost_reason': lead.lost_reason,
        'next_followup_date': _iso(lead.next_followup_date),
        'last_followup_date': _iso(lead.last_followup_date),
        'changed_at': _iso(lead.profit_changed_at or lead.updated_at),
    }


def followup_payload(followup):
    staff = followup.staff
    return {
        'uid': str(followup.profit_sync_uid),
        'lead_uid': str(followup.lead.profit_sync_uid),
        'method': followup.method,
        'summary': followup.summary,
        'outcome': followup.outcome,
        'next_action': followup.next_action,
        'next_followup_date': _iso(followup.next_followup_date),
        'interaction_time': _iso(followup.interaction_time),
        'staff_name': followup.external_staff_name or (staff.get_full_name() or staff.username),
    }


# ---------------------------------------------------------------- inbound

def _target_company():
    from tenants.models import Company
    config = _config()
    company = config.target_company if config and config.target_company_id else None
    code = os.environ.get('PROFIT_SYNC_COMPANY_CODE', '').strip()
    if not company and code:
        company = Company.objects.filter(code__iexact=code).first()
    company = company or Company.objects.filter(is_active=True).order_by('id').first()
    if not company:
        raise SyncError('No company is set up to receive ProFit leads.')
    return company


def _next_lead_number(company):
    count = Lead.objects.filter(company=company).count() + 1
    number = f"LD-{10000 + count}"
    while Lead.objects.filter(company=company, lead_number=number).exists():
        count += 1
        number = f"LD-{10000 + count}"
    return number


@transaction.atomic
def apply_lead_payload(data, force=False):
    """Create or update a lead from ProFit. ProFit owns TRIAL/WON and the gym link, so they are accepted as sent."""
    uid = data.get('uid')
    if not uid:
        raise SyncError('uid is required')

    lead = Lead.objects.select_for_update().filter(profit_sync_uid=uid).first()
    changed_at = _dt(data.get('changed_at')) or timezone.now()
    if lead and not force and lead.profit_changed_at and changed_at < lead.profit_changed_at:
        return lead  # stale; ours is newer

    if not lead:
        company = _target_company()
        lead = Lead(
            company=company,
            lead_number=_next_lead_number(company),
            profit_sync_uid=uid,
            sync_to_profit=True,
            service_interested=SERVICE_LABEL,
            industry='Fitness',
        )

    lead.company_name = (data.get('name') or lead.company_name or 'Unnamed gym')[:255]
    lead.contact_person = (data.get('contact_person') or lead.contact_person or '-')[:255]
    lead.phone = (data.get('phone') or lead.phone or '')[:50]
    lead.email = data.get('email') or ''
    lead.address = data.get('address') or ''
    lead.source = (data.get('source') or lead.source or 'Website')[:100]
    if data.get('priority') in dict(Lead.PRIORITY_CHOICES):
        lead.priority = data['priority']
    try:
        lead.estimated_value = Decimal(str(data.get('estimated_value') or '0'))
    except InvalidOperation:
        pass
    lead.notes = data.get('notes') or ''
    lead.lost_reason = data.get('lost_reason') or ''

    status = data.get('status')
    if status in dict(Lead.STATUS_CHOICES):
        lead.status = status
        lead.pipeline_stage = dict(Lead.STATUS_CHOICES)[status]
        lead.conversion_probability = {'WON': 100, 'LOST': 0, 'TRIAL': 90}.get(status, lead.conversion_probability)

    lead.next_followup_date = None if lead.status == 'LOST' else _dt(data.get('next_followup_date'))
    if data.get('last_followup_date'):
        lead.last_followup_date = _dt(data['last_followup_date'])
    if 'gym_id' in data:
        lead.profit_gym_id = data.get('gym_id')
    if 'trial_ends_at' in data:
        lead.profit_trial_ends_at = _dt(data.get('trial_ends_at'))

    lead.profit_changed_at = changed_at
    lead.profit_needs_sync = False
    lead.profit_last_synced_at = timezone.now()
    lead.save()

    if lead.status == 'WON' and not lead.converted_customer.exists():
        # A gym was converted in ProFit: register the customer here too.
        from crm.services import convert_lead_to_customer
        convert_lead_to_customer(lead, sync_user())
        Lead.objects.filter(pk=lead.pk).update(profit_needs_sync=False)
        lead.refresh_from_db()
    return lead


def apply_followup_payload(data):
    uid = data.get('uid')
    lead = Lead.objects.filter(profit_sync_uid=data.get('lead_uid')).first()
    if not uid or not lead:
        raise SyncError('unknown lead')
    followup = LeadFollowup.objects.filter(profit_sync_uid=uid).first() or LeadFollowup(
        profit_sync_uid=uid, lead=lead, staff=sync_user()
    )
    followup.method = data.get('method') if data.get('method') in dict(LeadFollowup.METHOD_CHOICES) else 'PHONE'
    followup.summary = data.get('summary') or ''
    followup.outcome = (data.get('outcome') or '')[:255]
    followup.next_action = (data.get('next_action') or '')[:255]
    followup.next_followup_date = _dt(data.get('next_followup_date'))
    followup.external_staff_name = (data.get('staff_name') or '')[:255]
    followup.profit_needs_sync = False
    followup.save()
    if data.get('interaction_time'):  # auto_now_add: set after insert
        LeadFollowup.objects.filter(pk=followup.pk).update(interaction_time=_dt(data['interaction_time']))
    return followup


# ---------------------------------------------------------------- outbound

# Cloudflare (and some WAFs) block Python's default "Python-urllib" user agent with
# a 403 "error code: 1010", so identify ourselves explicitly.
USER_AGENT = 'ByteBoot-CRM-Sync/1.0 (+server-to-server)'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Don't follow redirects: urllib turns a redirected POST into a GET and drops the body."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f'Redirected to {newurl}', headers, fp)


_opener = urllib.request.build_opener(_NoRedirect)


def _describe_http_error(exc, body):
    server = ' '.join(exc.headers.get_all('Server') or []).lower() if exc.headers else ''
    location = exc.headers.get('Location', '') if exc.headers else ''
    try:
        message = json.loads(body or '{}').get('error')
    except ValueError:
        message = None
    if exc.code in (301, 302, 303, 307, 308):
        hint = ' Use the https:// address.' if location.startswith('https://') else ''
        return f'ProFit redirected the request to {location or "another address"}.{hint} Enter the final address in Company Settings.'
    if exc.code == 401:
        return 'ProFit rejected the token. Use exactly the same token in both apps.'
    if exc.code == 403 and ('cloudflare' in server or 'error code' in body):
        return (f'Cloudflare blocked the request before it reached ProFit ({body.strip()[:80] or "403"}). '
                'Allow server-to-server calls to /crm-sync/ in Cloudflare (WAF skip rule or turn off Browser Integrity Check for that path).')
    if message:
        return message  # ProFit's own explanation, e.g. "A gym with this email already exists."
    if exc.code == 403:
        return 'ProFit refused the request (403). A firewall or security rule is blocking /crm-sync/.'
    if exc.code == 404:
        return 'ProFit was reached, but /crm-sync/ was not found. Deploy the latest ProFit code and check the address.'
    if exc.code == 405:
        return 'ProFit answered 405: the request arrived as GET. Usually an http→https redirect; use the https:// address.'
    if exc.code >= 500:
        return f'ProFit had a server error (HTTP {exc.code}). Check its error log; run migrations there if needed.'
    return f'ProFit returned HTTP {exc.code}.'


def _post(path, payload):
    token = sync_token()
    request = urllib.request.Request(
        f"{remote_url()}/crm-sync/{path}",
        data=json.dumps(payload).encode(),
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': USER_AGENT,
            'Authorization': f"Bearer {token}",
            # Some servers (Apache/mod_wsgi, certain proxies) strip Authorization.
            'X-CRM-Sync-Token': token,
        },
        method='POST',
    )
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode(errors='replace')[:500]
        except Exception:
            body = ''
        raise SyncError(_describe_http_error(exc, body))
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, 'reason', exc))
        if 'CERTIFICATE_VERIFY_FAILED' in reason:
            raise SyncError(f"ProFit's SSL certificate could not be verified ({reason}). Fix the certificate chain on that server.")
        raise SyncError(f'ProFit could not be reached at {remote_url()}: {reason}. Check the address, DNS and outbound HTTPS from this server.')
    except (OSError, ValueError) as exc:
        raise SyncError(f'ProFit could not be reached: {exc}')


def enable_sync(lead):
    """Tag a lead for ProFit and queue it together with its existing follow-ups."""
    if not lead.profit_sync_uid:
        lead.profit_sync_uid = uuid.uuid4()
    lead.sync_to_profit = True
    lead.save(update_fields=['profit_sync_uid', 'sync_to_profit', 'updated_at'])
    for followup in lead.followups.filter(profit_sync_uid__isnull=True):
        followup.profit_sync_uid = uuid.uuid4()
        followup.profit_needs_sync = True
        followup.save(update_fields=['profit_sync_uid', 'profit_needs_sync'])


def mark_changed(lead):
    """Record a local change so it wins over older ProFit data and gets pushed."""
    if not lead.sync_to_profit:
        return
    if not lead.profit_sync_uid:
        enable_sync(lead)
    lead.profit_changed_at = timezone.now()
    lead.profit_needs_sync = True
    Lead.objects.filter(pk=lead.pk).update(
        profit_changed_at=lead.profit_changed_at, profit_needs_sync=True
    )


def queue_followup(followup):
    if followup.lead.sync_to_profit:
        followup.profit_sync_uid = followup.profit_sync_uid or uuid.uuid4()
        followup.profit_needs_sync = True
        followup.save(update_fields=['profit_sync_uid', 'profit_needs_sync'])


def push_lead(lead):
    """Push a ProFit lead and its unsynced follow-ups. Returns True when everything went through."""
    if not lead.sync_to_profit or not is_configured():
        return False
    if not lead.profit_sync_uid:
        enable_sync(lead)
    try:
        _post('lead/', lead_payload(lead))
    except SyncError as exc:
        logger.warning('ProFit sync: pushing lead %s failed: %s', lead.lead_number, exc)
        return False
    Lead.objects.filter(pk=lead.pk, profit_changed_at=lead.profit_changed_at).update(
        profit_needs_sync=False, profit_last_synced_at=timezone.now()
    )
    ok = True
    for followup in lead.followups.filter(profit_needs_sync=True).select_related('staff').order_by('interaction_time'):
        try:
            _post('followup/', followup_payload(followup))
        except SyncError as exc:
            logger.warning('ProFit sync: pushing follow-up %s failed: %s', followup.pk, exc)
            ok = False
            continue
        LeadFollowup.objects.filter(pk=followup.pk).update(profit_needs_sync=False)
    return ok


def push_pending(everything=False):
    pushed = failed = 0
    if everything:
        LeadFollowup.objects.filter(lead__sync_to_profit=True, profit_sync_uid__isnull=False).update(profit_needs_sync=True)
        leads = Lead.objects.filter(sync_to_profit=True)
    else:
        leads = Lead.objects.filter(sync_to_profit=True).filter(
            profit_needs_sync=True
        ) | Lead.objects.filter(sync_to_profit=True, followups__profit_needs_sync=True)
    for lead in leads.distinct():
        if push_lead(lead):
            pushed += 1
        else:
            failed += 1
    return pushed, failed


def remote_action(lead, action, extra):
    """Run Start Trial ('start-trial') or Convert ('convert') in ProFit and apply the result here."""
    if not is_configured():
        raise SyncError('ProFit sync is not configured (PROFIT_CRM_URL, CRM_SYNC_TOKEN).')
    if not lead.sync_to_profit or not lead.profit_sync_uid:
        enable_sync(lead)
    if not lead.profit_changed_at:
        mark_changed(lead)
    result = _post(f'leads/{lead.profit_sync_uid}/{action}/', {'lead': lead_payload(lead), **extra})
    lead = apply_lead_payload(result['lead'], force=True)
    for data in result.get('followups', []):
        apply_followup_payload(data)
    push_lead(lead)  # flush any follow-ups that had not reached ProFit yet
    return lead


def disable_sync(lead, staff_name=''):
    """Turn a Gym CRM lead back into a normal lead.

    ProFit closes its copy as Lost (history kept). The sync id is kept, so adding the
    lead again later reconnects to the same ProFit record. Leads with a ProFit gym
    can't be removed: the gym account depends on the link.
    """
    if lead.profit_gym_id:
        raise SyncError(f'This lead has ProFit gym #{lead.profit_gym_id}, so it must stay in the Gym CRM.')
    reached_profit = bool(lead.profit_last_synced_at or lead.followups.filter(
        profit_sync_uid__isnull=False, profit_needs_sync=False).exists())
    if reached_profit and lead.profit_sync_uid:
        if not is_configured():
            raise SyncError('ProFit is not connected, so it can\'t be told to close this lead. Connect it in Company Settings first.')
        result = _post(f'leads/{lead.profit_sync_uid}/detach/', {'staff_name': staff_name})
        for data in result.get('followups', []):
            apply_followup_payload(data)
    Lead.objects.filter(pk=lead.pk).update(sync_to_profit=False, profit_needs_sync=False)
    LeadFollowup.objects.filter(lead=lead).update(profit_needs_sync=False)
    lead.refresh_from_db()
    return lead
