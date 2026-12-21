import csv

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = (
        "Reconcile accepted connections against a LinkedIn followers scan, "
        "flagging unfollowed leads as unfollowed_no_contact (dry-run by default)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--handle",
            help="Django username (default: first active profile).",
        )
        parser.add_argument(
            "--scan",
            action="store_true",
            help="Scrape the followers page live (daemon must not use this account).",
        )
        parser.add_argument(
            "--file",
            help="Read follower URLs/URNs from a file (one per line).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=5000,
            help="Max followers to scan with --scan (default: 5000).",
        )
        parser.add_argument(
            "--reported-total",
            type=int,
            default=None,
            help="Expected total follower count for the coverage safety gate.",
        )
        parser.add_argument(
            "--min-coverage",
            type=float,
            default=0.95,
            help="Minimum fraction of reported total required before flagging (default: 0.95).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist unfollowed_no_contact flags and close active Deals.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Bypass the coverage safety check (use with caution).",
        )
        parser.add_argument(
            "--export",
            help="Write a CSV of accepted connections and no-follow/no-contact status.",
        )

    def handle(self, *args, **options):
        from crm.models import Lead
        from linkedin.unfollow import reconcile_followers

        if options["export"]:
            self._export_csv(Lead, options["export"])
            if not options["scan"] and not options["file"]:
                return

        if options["scan"] and options["file"]:
            raise CommandError("Use either --scan or --file, not both.")
        if not options["scan"] and not options["file"]:
            raise CommandError("Provide --scan, --file, or --export.")

        reported_total = options["reported_total"]
        if options["scan"]:
            from linkedin.actions.followers import scan_followers_detailed
            from linkedin.browser.registry import get_or_create_session, resolve_profile

            profile = resolve_profile(options["handle"])
            if profile is None:
                raise CommandError("No active LinkedInProfile found.")
            session = get_or_create_session(profile)
            refs, scraped_total = scan_followers_detailed(session, limit=options["limit"])
            if reported_total is None:
                reported_total = scraped_total
        else:
            with open(options["file"], encoding="utf-8") as fh:
                refs = [line.strip() for line in fh if line.strip()]

        try:
            result = reconcile_followers(
                refs,
                reported_total=reported_total,
                min_coverage=options["min_coverage"],
                apply=options["apply"],
                force=options["force"],
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        mode = "APPLIED" if options["apply"] else "DRY-RUN"
        self.stdout.write(
            f"[{mode}] scanned={result['scanned']} "
            f"reported_total={result['reported_total']} "
            f"candidates={result['candidates']} "
            f"still_following={result['still_following']} "
            f"skipped_no_urn={result['skipped_no_urn']} "
            f"missing={len(result['missing'])} "
            f"flagged={result['flagged']}"
        )
        for lead in result["missing"]:
            self.stdout.write(f"  - {lead.public_identifier} ({lead.urn or 'no-urn'})")

        if options["export"] and options["apply"]:
            self._export_csv(Lead, options["export"])

    def _export_csv(self, Lead, path: str) -> None:
        qs = Lead.objects.filter(connected_at__isnull=False).order_by(
            "unfollowed_no_contact", "public_identifier",
        )
        count = 0
        with open(path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow([
                "public_identifier",
                "linkedin_url",
                "urn",
                "connected_at",
                "unfollowed_no_contact",
                "unfollowed_at",
                "unfollowed_reason",
                "finance_opt_out",
            ])
            for lead in qs:
                writer.writerow([
                    lead.public_identifier,
                    lead.linkedin_url,
                    lead.urn or "",
                    lead.connected_at.isoformat() if lead.connected_at else "",
                    lead.unfollowed_no_contact,
                    lead.unfollowed_at.isoformat() if lead.unfollowed_at else "",
                    lead.unfollowed_reason,
                    lead.finance_opt_out,
                ])
                count += 1
        self.stdout.write(self.style.SUCCESS(f"Exported {count} accepted connection(s) to {path}"))
