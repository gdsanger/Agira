import logging

from django.core.management.base import BaseCommand

from core.services.watchdog.service import run_watchdog

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Prüft Items auf liegengebliebene und inkonsistente Zustände und pflegt die Watchdog-Befunde (täglicher Cron).'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Nur zählen, nichts schreiben (keine Befunde, keine Kommentare).',
        )
        parser.add_argument(
            '--project-id',
            type=int,
            action='append',
            help='Nur Items dieses Projekts prüfen (mehrfach angebbar).',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        result = run_watchdog(dry_run=dry_run, project_ids=options.get('project_id'))
        self.stdout.write(
            f"Watchdog{' (dry-run)' if dry_run else ''}: "
            f"{result.created} neu, {result.refreshed} bestätigt, {result.resolved} geschlossen."
        )
