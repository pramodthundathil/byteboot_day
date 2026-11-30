import json
import uuid
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from crm import profit_sync
from crm.models import Customer, Lead
from crm.services import bulk_update_lead_status, record_lead_followup
from tenants.models import Company, CompanyMembership, UserProfile

TOKEN = 'test-token'
ENV = {'PROFIT_CRM_URL': 'http://profit', 'CRM_SYNC_TOKEN': TOKEN, 'PROFIT_SYNC_COMPANY_CODE': 'BB'}


@mock.patch.dict('os.environ', ENV)
class ProfitSyncTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='ByteBoot', code='BB', is_active=True)
        self.user = User.objects.create_user('admin', password='pw', is_superuser=True, is_staff=True)
        UserProfile.objects.create(user=self.user, active_company=self.company)
        CompanyMembership.objects.create(user=self.user, company=self.company, role='COMPANY_ADMIN', is_active=True)
        profit_sync.set_gym_crm_enabled(self.company, True)
        self.client.force_login(self.user)

    def make_lead(self, **kwargs):
        lead = Lead.objects.create(company=self.company, lead_number=f'LD-{Lead.objects.count() + 1}',
                                   company_name='Iron Den', contact_person='Asha', phone='9876543210',
                                   service_interested='ProFit Gym', **kwargs)
        if lead.sync_to_profit:
            profit_sync.enable_sync(lead)
        return lead

    def post_sync(self, path, payload, token=TOKEN):
        return self.client.post(f'/crm-sync/{path}', json.dumps(payload), content_type='application/json',
                                HTTP_AUTHORIZATION=f'Bearer {token}')

    # ---- inbound
    def test_inbound_lead_created_in_configured_company(self):
        uid = str(uuid.uuid4())
        self.assertEqual(self.post_sync('lead/', {'uid': uid, 'name': 'Pulse', 'status': 'CONTACTED'}).status_code, 200)
        lead = Lead.objects.get(profit_sync_uid=uid)
        self.assertEqual(lead.company, self.company)
        self.assertTrue(lead.sync_to_profit)
        self.assertFalse(lead.profit_needs_sync)

    def test_inbound_bad_token(self):
        self.assertEqual(self.post_sync('lead/', {'uid': str(uuid.uuid4())}, token='x').status_code, 401)

    def test_inbound_won_registers_customer(self):
        uid = str(uuid.uuid4())
        self.post_sync('lead/', {'uid': uid, 'name': 'Pulse', 'email': 'p@example.com', 'status': 'WON', 'gym_id': 7})
        lead = Lead.objects.get(profit_sync_uid=uid)
        self.assertEqual(lead.status, 'WON')
        self.assertEqual(lead.profit_gym_id, 7)
        self.assertTrue(Customer.objects.filter(lead_reference=lead).exists())

    def test_inbound_followup(self):
        lead = self.make_lead(sync_to_profit=True)
        response = self.post_sync('followup/', {'uid': str(uuid.uuid4()), 'lead_uid': str(lead.profit_sync_uid),
                                                'summary': 'Called from ProFit', 'staff_name': 'Root',
                                                'interaction_time': timezone.now().isoformat()})
        self.assertEqual(response.status_code, 200)
        f = lead.followups.get()
        self.assertEqual(f.external_staff_name, 'Root')
        self.assertFalse(f.profit_needs_sync)

    # ---- status guard
    def test_followup_cannot_set_trial_or_profit_won(self):
        lead = self.make_lead(sync_to_profit=True)
        with mock.patch.object(profit_sync, 'push_lead'):
            with self.captureOnCommitCallbacks(execute=True):
                record_lead_followup(lead, self.user, 'PHONE', 'x', new_status='WON')
                record_lead_followup(lead, self.user, 'PHONE', 'x', new_status='TRIAL')
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'NEW')

    def test_trial_never_manual_even_for_plain_leads(self):
        lead = self.make_lead()
        self.assertFalse(profit_sync.manual_status_allowed(lead, 'TRIAL'))
        self.assertTrue(profit_sync.manual_status_allowed(lead, 'WON'))

    def test_bulk_status_skips_profit_won(self):
        plain = self.make_lead()
        synced = self.make_lead(sync_to_profit=True)
        with mock.patch.object(profit_sync, 'push_lead'):
            bulk_update_lead_status(self.company, [plain.id, synced.id], 'WON', self.user)
            self.assertEqual(bulk_update_lead_status(self.company, [plain.id], 'TRIAL', self.user), 0)
        plain.refresh_from_db(); synced.refresh_from_db()
        self.assertEqual(plain.status, 'WON')
        self.assertEqual(synced.status, 'NEW')

    def test_plain_convert_redirects_profit_leads(self):
        lead = self.make_lead(sync_to_profit=True)
        response = self.client.post(reverse('crm:lead_convert', args=[lead.id]))
        self.assertRedirects(response, reverse('crm:lead_profit_convert', args=[lead.id]), fetch_redirect_response=False)
        self.assertFalse(Customer.objects.exists())

    # ---- outbound
    def test_followup_pushes_lead_and_followup(self):
        lead = self.make_lead(sync_to_profit=True)
        with mock.patch.object(profit_sync, '_post', return_value={'ok': True}) as post:
            with self.captureOnCommitCallbacks(execute=True):
                record_lead_followup(lead, self.user, 'PHONE', 'Called', new_status='QUALIFIED')
        self.assertEqual([c.args[0] for c in post.call_args_list], ['lead/', 'followup/'])
        self.assertEqual(post.call_args_list[0].args[1]['status'], 'QUALIFIED')
        lead.refresh_from_db()
        self.assertFalse(lead.profit_needs_sync)

    def test_start_trial_applies_profit_result(self):
        lead = self.make_lead(sync_to_profit=True)
        result = {'ok': True, 'lead': {**profit_sync.lead_payload(lead), 'status': 'TRIAL', 'gym_id': 42,
                                       'trial_ends_at': timezone.now().isoformat(),
                                       'changed_at': timezone.now().isoformat()},
                  'followups': [{'uid': str(uuid.uuid4()), 'lead_uid': str(lead.profit_sync_uid),
                                 'method': 'SYSTEM', 'summary': 'Trial started', 'staff_name': 'admin'}]}
        with mock.patch.object(profit_sync, '_post', return_value=result) as post:
            response = self.client.post(reverse('crm:lead_profit_trial', args=[lead.id]), {
                'email': 'iron@example.com', 'phone': '9876543210', 'password': 'secret1',
                'confirm_password': 'secret1', 'trial_days': '15'})
        self.assertRedirects(response, reverse('crm:lead_detail', args=[lead.id]), fetch_redirect_response=False)
        self.assertEqual(post.call_args_list[0].args[0], f'leads/{lead.profit_sync_uid}/start-trial/')
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.profit_gym_id), ('TRIAL', 42))
        self.assertEqual(lead.followups.get().method, 'SYSTEM')

    def test_profit_error_is_shown_and_nothing_changes(self):
        lead = self.make_lead(sync_to_profit=True)
        with mock.patch.object(profit_sync, '_post', side_effect=profit_sync.SyncError('email taken')):
            response = self.client.post(reverse('crm:lead_profit_convert', args=[lead.id]), {
                'email': 'x@example.com', 'phone': '9876543210', 'password': 'secret1',
                'confirm_password': 'secret1', 'months': '12'})
        self.assertContains(response, 'email taken')
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'NEW')

    def test_pages_render(self):
        lead = self.make_lead(sync_to_profit=True)
        for name in ('crm:lead_detail', 'crm:lead_edit', 'crm:lead_profit_trial', 'crm:lead_profit_convert'):
            self.assertEqual(self.client.get(reverse(name, args=[lead.id])).status_code, 200, name)
        self.assertEqual(self.client.get(reverse('crm:lead_create')).status_code, 200)


class ProfitSyncSettingsTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='ByteBoot', code='BB', is_active=True)
        self.user = User.objects.create_user('admin', password='pw', is_superuser=True, is_staff=True)
        UserProfile.objects.create(user=self.user, active_company=self.company)
        CompanyMembership.objects.create(user=self.user, company=self.company, role='COMPANY_ADMIN', is_active=True)
        self.client.force_login(self.user)

    def test_company_settings_configures_sync(self):
        import os
        with mock.patch.dict('os.environ', {}, clear=False):
            for k in ('PROFIT_CRM_URL', 'CRM_SYNC_TOKEN', 'PROFIT_SYNC_COMPANY_CODE'):
                os.environ.pop(k, None)
            url = reverse('tenants:company_settings')
            self.assertNotContains(self.client.get(url), 'name="token"')  # hidden until Gym CRM is on
            self.client.post(url, {'section': 'profit_sync', 'profit_url': 'http://x', 'token': 't', 'enabled': 'on'})
            from crm.models import ProfitSyncConfig as PSC
            self.assertFalse(PSC.objects.exists())  # refused while disabled
            self.client.post(url, {'section': 'gym_crm_toggle', 'gym_crm_enabled': 'on'})
            self.company.refresh_from_db()
            self.assertTrue(profit_sync.gym_crm_enabled(self.company))
            self.assertContains(self.client.get(url), 'name="token"')
            # old CRM link now lands on company settings
            self.assertRedirects(self.client.get(reverse('crm:profit_sync_settings')), url + '#profit-sync',
                                 fetch_redirect_response=False)

            self.client.post(url, {'section': 'profit_sync', 'generate_token': '1', 'profit_url': 'http://profit'})
            from crm.models import ProfitSyncConfig
            token = ProfitSyncConfig.load().token
            self.assertGreater(len(token), 30)

            with mock.patch.object(profit_sync, '_post', return_value={'ok': True}):
                response = self.client.post(url, {'section': 'profit_sync', 'profit_url': 'http://profit/',
                                                  'token': token, 'enabled': 'on', 'test': '1'}, follow=True)
            self.assertContains(response, 'Connected to ProFit')
            self.assertTrue(profit_sync.is_configured())
            self.assertEqual(profit_sync._target_company(), self.company)
            self.company.refresh_from_db()
            self.assertEqual(self.company.name, 'ByteBoot')  # company profile untouched
            r = self.client.post('/crm-sync/ping/', '{}', content_type='application/json',
                                 HTTP_AUTHORIZATION=f'Bearer {token}')
            self.assertEqual(r.status_code, 200)

    def test_staff_cannot_change_integration(self):
        staff = User.objects.create_user('staff', password='pw')
        UserProfile.objects.create(user=staff, active_company=self.company)
        CompanyMembership.objects.create(user=staff, company=self.company, role='STAFF', is_active=True)
        self.client.force_login(staff)
        url = reverse('tenants:company_settings')
        self.assertNotContains(self.client.get(url), 'Gym CRM (ProFit)')
        self.client.post(url, {'section': 'gym_crm_toggle', 'gym_crm_enabled': 'on'})
        self.company.refresh_from_db()
        self.assertFalse(profit_sync.gym_crm_enabled(self.company))
        self.client.post(url, {'section': 'profit_sync', 'profit_url': 'http://evil', 'token': 'x', 'enabled': 'on'})
        from crm.models import ProfitSyncConfig
        self.assertFalse(ProfitSyncConfig.objects.exists())


@mock.patch.dict('os.environ', ENV)
class GymCrmToggleTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='ByteBoot', code='BB', is_active=True)
        self.user = User.objects.create_user('admin', password='pw', is_superuser=True, is_staff=True)
        UserProfile.objects.create(user=self.user, active_company=self.company)
        CompanyMembership.objects.create(user=self.user, company=self.company, role='COMPANY_ADMIN', is_active=True)
        self.client.force_login(self.user)
        self.lead = Lead.objects.create(company=self.company, lead_number='LD-1', company_name='Iron Den',
                                        contact_person='Asha', phone='9876543210', email='iron@example.com')

    def test_disabled_company_sees_no_gym_options(self):
        self.assertNotContains(self.client.get(reverse('crm:lead_create')), 'sync_to_profit')
        self.assertNotContains(self.client.get(reverse('crm:lead_edit', args=[self.lead.id])), 'sync_to_profit')
        self.assertNotContains(self.client.get(reverse('crm:lead_detail', args=[self.lead.id])), 'id="profit-gym"')
        self.client.post(reverse('crm:lead_create'), {'company_name': 'X', 'contact_person': 'Y', 'phone': '1',
                                                      'sync_to_profit': 'on'})
        self.assertFalse(Lead.objects.filter(sync_to_profit=True).exists())
        response = self.client.get(reverse('crm:lead_profit_trial', args=[self.lead.id]))
        self.assertRedirects(response, reverse('crm:lead_detail', args=[self.lead.id]), fetch_redirect_response=False)

    def test_enabled_company_shows_options_and_add_to_gym_crm(self):
        profit_sync.set_gym_crm_enabled(self.company, True)
        self.assertContains(self.client.get(reverse('crm:lead_create')), 'sync_to_profit')
        self.assertContains(self.client.get(reverse('crm:lead_detail', args=[self.lead.id])), 'Add to Gym CRM')
        with mock.patch.object(profit_sync, '_post', return_value={'ok': True}):
            self.client.post(reverse('crm:lead_profit_enable', args=[self.lead.id]))
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.sync_to_profit)

    def test_existing_customer_gets_gym(self):
        from crm.services import convert_lead_to_customer
        profit_sync.set_gym_crm_enabled(self.company, True)
        customer = convert_lead_to_customer(self.lead, self.user)
        self.lead.refresh_from_db()
        page = self.client.get(reverse('crm:lead_detail', args=[self.lead.id]))
        self.assertContains(page, 'Create Gym in ProFit')
        self.assertContains(page, customer.customer_code)

        def fake_post(path, payload):
            if not path.endswith('/convert/'):
                return {'ok': True}  # follow-up push after the action
            return {'ok': True, 'lead': {**payload['lead'], 'status': 'WON', 'gym_id': 9,
                                         'changed_at': timezone.now().isoformat()}, 'followups': []}
        with mock.patch.object(profit_sync, '_post', side_effect=fake_post):
            response = self.client.post(reverse('crm:lead_profit_convert', args=[self.lead.id]), {
                'email': 'iron@example.com', 'phone': '9876543210', 'password': 'secret1',
                'confirm_password': 'secret1', 'months': '12'})
        self.assertRedirects(response, reverse('crm:lead_detail', args=[self.lead.id]), fetch_redirect_response=False)
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.profit_gym_id, self.lead.sync_to_profit), (9, True))
        self.assertEqual(Customer.objects.count(), 1)  # existing customer kept, no duplicate

    def test_failed_create_does_not_leave_lead_linked(self):
        from crm.services import convert_lead_to_customer
        profit_sync.set_gym_crm_enabled(self.company, True)
        convert_lead_to_customer(self.lead, self.user)
        with mock.patch.object(profit_sync, '_post', side_effect=profit_sync.SyncError('email taken')):
            response = self.client.post(reverse('crm:lead_profit_convert', args=[self.lead.id]), {
                'email': 'iron@example.com', 'phone': '9876543210', 'password': 'secret1',
                'confirm_password': 'secret1', 'months': '12'})
        self.assertContains(response, 'email taken')
        self.lead.refresh_from_db()
        self.assertFalse(self.lead.sync_to_profit)


@mock.patch.dict('os.environ', ENV)
class LeadCreateGymSectionTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='ByteBoot', code='BB', is_active=True)
        self.user = User.objects.create_user('admin', password='pw', is_superuser=True, is_staff=True)
        UserProfile.objects.create(user=self.user, active_company=self.company)
        CompanyMembership.objects.create(user=self.user, company=self.company, role='COMPANY_ADMIN', is_active=True)
        self.client.force_login(self.user)

    def test_section_only_when_enabled(self):
        self.assertNotContains(self.client.get(reverse('crm:lead_create')), 'Gym CRM')
        profit_sync.set_gym_crm_enabled(self.company, True)
        page = self.client.get(reverse('crm:lead_create'))
        self.assertContains(page, 'Gym CRM')
        self.assertContains(page, 'name="after_save"')

    def test_create_and_start_trial(self):
        profit_sync.set_gym_crm_enabled(self.company, True)
        with mock.patch.object(profit_sync, '_post', return_value={'ok': True}):
            response = self.client.post(reverse('crm:lead_create'), {
                'company_name': 'Pulse', 'contact_person': 'Ravi', 'phone': '9876543210',
                'sync_to_profit': 'on', 'after_save': 'trial'})
        lead = Lead.objects.get(company_name='Pulse')
        self.assertTrue(lead.sync_to_profit)
        self.assertEqual(lead.service_interested, 'ProFit Gym')
        self.assertRedirects(response, reverse('crm:lead_profit_trial', args=[lead.id]), fetch_redirect_response=False)

    def test_after_save_ignored_without_sync(self):
        profit_sync.set_gym_crm_enabled(self.company, True)
        response = self.client.post(reverse('crm:lead_create'), {
            'company_name': 'Plain', 'contact_person': 'Ravi', 'phone': '1', 'after_save': 'convert'})
        lead = Lead.objects.get(company_name='Plain')
        self.assertRedirects(response, reverse('crm:lead_detail', args=[lead.id]), fetch_redirect_response=False)


@mock.patch.dict('os.environ', ENV)
class RemoveFromGymCrmTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='ByteBoot', code='BB', is_active=True)
        self.user = User.objects.create_user('admin', password='pw', is_superuser=True, is_staff=True)
        UserProfile.objects.create(user=self.user, active_company=self.company)
        CompanyMembership.objects.create(user=self.user, company=self.company, role='COMPANY_ADMIN', is_active=True)
        profit_sync.set_gym_crm_enabled(self.company, True)
        self.client.force_login(self.user)
        self.lead = Lead.objects.create(company=self.company, lead_number='LD-1', company_name='Iron Den',
                                        contact_person='Asha', phone='9876543210')

    def test_buttons_have_confirmation(self):
        page = self.client.get(reverse('crm:lead_detail', args=[self.lead.id])).content.decode()
        self.assertIn('data-confirm-title="Add Iron Den to the Gym CRM?"', page)
        self.assertIn('id="confirmDialog"', page)
        self.assertNotIn('return confirm(', page)  # styled dialog, not the browser popup
        profit_sync.enable_sync(self.lead)
        page = self.client.get(reverse('crm:lead_detail', args=[self.lead.id])).content.decode()
        self.assertIn('data-confirm-title="Remove Iron Den from the Gym CRM?"', page)
        self.assertIn('data-confirm-tone="danger"', page)

    def test_remove_tells_profit_and_becomes_normal(self):
        profit_sync.enable_sync(self.lead)
        Lead.objects.filter(pk=self.lead.pk).update(profit_last_synced_at=timezone.now())
        with mock.patch.object(profit_sync, '_post', return_value={'ok': True, 'followups': []}) as post:
            self.client.post(reverse('crm:lead_profit_disable', args=[self.lead.id]))
        self.assertTrue(post.call_args.args[0].endswith('/detach/'))
        self.lead.refresh_from_db()
        self.assertFalse(self.lead.sync_to_profit)
        self.assertIsNotNone(self.lead.profit_sync_uid)  # kept so re-adding reconnects
        page = self.client.get(reverse('crm:lead_detail', args=[self.lead.id]))
        self.assertContains(page, 'Add to Gym CRM')

    def test_never_synced_lead_removed_locally(self):
        profit_sync.enable_sync(self.lead)
        with mock.patch.object(profit_sync, '_post') as post:
            self.client.post(reverse('crm:lead_profit_disable', args=[self.lead.id]))
        post.assert_not_called()
        self.lead.refresh_from_db()
        self.assertFalse(self.lead.sync_to_profit)

    def test_lead_with_gym_cannot_be_removed(self):
        profit_sync.enable_sync(self.lead)
        Lead.objects.filter(pk=self.lead.pk).update(profit_gym_id=5, status='TRIAL')
        page = self.client.get(reverse('crm:lead_detail', args=[self.lead.id]))
        self.assertNotContains(page, 'Remove from Gym CRM')
        self.client.post(reverse('crm:lead_profit_disable', args=[self.lead.id]))
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.sync_to_profit)

    def test_profit_unreachable_keeps_lead_synced(self):
        profit_sync.enable_sync(self.lead)
        Lead.objects.filter(pk=self.lead.pk).update(profit_last_synced_at=timezone.now())
        with mock.patch.object(profit_sync, '_post', side_effect=profit_sync.SyncError('ProFit could not be reached')):
            response = self.client.post(reverse('crm:lead_profit_disable', args=[self.lead.id]), follow=True)
        self.assertContains(response, 'Could not remove from Gym CRM')
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.sync_to_profit)


class ProfitClientHardeningTests(TestCase):
    def test_headers_and_cloudflare_message(self):
        import http.server, threading
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                seen['ua'], seen['x'] = self.headers.get('User-Agent'), self.headers.get('X-CRM-Sync-Token')
                self.send_response(403); self.send_header('Server', 'cloudflare'); self.end_headers()
                self.wfile.write(b'error code: 1010')

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        from crm.models import ProfitSyncConfig
        ProfitSyncConfig.objects.create(profit_url=f'http://127.0.0.1:{server.server_port}', token='tok')
        ok, message = profit_sync.test_connection()
        self.assertFalse(ok)
        self.assertIn('Cloudflare blocked', message)
        self.assertNotIn('Python-urllib', seen['ua'])
        self.assertEqual(seen['x'], 'tok')

    def test_inbound_accepts_x_token(self):
        from crm.models import ProfitSyncConfig
        ProfitSyncConfig.objects.create(profit_url='http://x', token='tok')
        r = self.client.post('/crm-sync/ping/', '{}', content_type='application/json', HTTP_X_CRM_SYNC_TOKEN='tok')
        self.assertEqual(r.status_code, 200)
