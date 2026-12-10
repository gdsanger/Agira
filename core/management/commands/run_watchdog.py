import logging

from django.core.management.base import BaseCommand

from core.services.watchdog.ai_check import run_ai_watchdog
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

        parser.add_argument(
            '--ai',
            action='store_true',
            help='KI-Watchdog ausführen (offene Items auf Unklarheiten prüfen) statt der Regeln.',
        )
        parser.add_argument(
            '--limit',
            type=int,
            default=20,
            help='Höchstanzahl der Items, die der KI-Watchdog pro Lauf prüft (Default 20).',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        if options['ai']:
            if dry_run:
                from django.utils import timezone

                from core.services.watchdog.ai_check import select_items

                due = select_items(timezone.now(), options['limit'])
                self.stdout.write(f'KI-Watchdog (dry-run): {len(due)} Item(s) wären fällig.')
                return
            ai = run_ai_watchdog(limit=options['limit'])
            self.stdout.write(
                f'KI-Watchdog: {ai.checked} geprüft, {ai.created} neu, {ai.refreshed} bestätigt, '
                f'{ai.resolved} geschlossen, {ai.unreadable} unlesbar.'
            )
            return
        result = run_watchdog(dry_run=dry_run, project_ids=options.get('project_id'))
        self.stdout.write(
            f"Watchdog{' (dry-run)' if dry_run else ''}: "
            f"{result.created} neu, {result.refreshed} bestätigt, {result.resolved} geschlossen."
        )
