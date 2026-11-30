from django.core.management.base import BaseCommand

from crm import profit_sync


class Command(BaseCommand):
    help = 'Push ProFit-tagged leads and follow-ups that have not reached ProFit yet. Run from cron.'

    def handle(self, *args, **options):
        if not profit_sync.is_configured():
            self.stderr.write('Set PROFIT_CRM_URL and CRM_SYNC_TOKEN first.')
            return
        pushed, failed = profit_sync.push_pending()
        self.stdout.write(f'Synced {pushed} lead(s), {failed} failed.')
