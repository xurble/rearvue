from django.core.management.base import BaseCommand

from rvmcp.housekeeping import purge_expired_mcp_state


class Command(BaseCommand):
    help = (
        "Remove expired MCP export files and records, and archive payloads of finished jobs. "
        "run_mcp_jobs already does this every minute; use this command when no worker runs."
    )

    def handle(self, *args, **options):
        counts = purge_expired_mcp_state()
        summary = ", ".join(f"{name}={count}" for name, count in counts.items())
        self.stdout.write(f"Purged expired MCP state: {summary}.")
