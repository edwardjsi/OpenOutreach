import sys

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Import LinkedIn followers into a SEQUENCE campaign and start the sequence."

    def add_arguments(self, parser):
        parser.add_argument("--campaign", required=True, help="Campaign name (created if missing).")
        parser.add_argument("--file", help="Read contacts from this file (default: stdin).")
        parser.add_argument("--handle", help="Django username (default: first active profile).")
        parser.add_argument(
            "--scan", action="store_true",
            help="Scrape the followers page instead of reading a file.",
        )
        parser.add_argument(
            "--limit", type=int, default=0,
            help="Max contacts to import (0 = all).",
        )
        parser.add_argument(
            "--include-engaged", action="store_true",
            help="Also import leads already in another campaign.",
        )

    def handle(self, *args, **options):
        from linkedin.browser.registry import resolve_profile
        from linkedin.models import Campaign
        from linkedin.setup.followers import create_sequence_deals, parse_contacts
        from linkedin.tasks.scheduler import enqueue_send_intro

        profile = resolve_profile(options["handle"])
        if profile is None:
            raise CommandError("No active LinkedInProfile found.")

        name = options["campaign"]
        campaign = Campaign.objects.filter(name=name).first()
        if campaign is None:
            campaign = Campaign.objects.create(
                name=name,
                kind=Campaign.Kind.SEQUENCE,
                sequence_file="follower_messages.md",
                daily_message_limit=30,
                send_window=Campaign.SendWindow.MESSAGE_HOUR,
                campaign_objective=(
                    "Non-sales nudge to followers, pointing them at recent posts."
                ),
            )
        elif campaign.kind != Campaign.Kind.SEQUENCE:
            raise CommandError(
                f"{name!r} is a {campaign.kind} campaign, not a sequence campaign."
            )

        updates = []
        if not campaign.sequence_file:
            campaign.sequence_file = "follower_messages.md"
            updates.append("sequence_file")
        if campaign.daily_message_limit is None:
            campaign.daily_message_limit = 30
            updates.append("daily_message_limit")
        if campaign.send_window != Campaign.SendWindow.MESSAGE_HOUR:
            campaign.send_window = Campaign.SendWindow.MESSAGE_HOUR
            updates.append("send_window")
        if updates:
            campaign.save(update_fields=updates)
        campaign.users.add(profile.user)

        if options["scan"]:
            from linkedin.actions.followers import scan_followers
            from linkedin.browser.registry import get_or_create_session

            session = get_or_create_session(profile)
            session.campaign = campaign
            text = "\n".join(scan_followers(session, limit=options["limit"] or 2000))
        elif options["file"]:
            with open(options["file"], encoding="utf-8") as fh:
                text = fh.read()
        else:
            if sys.stdin.isatty():
                self.stdout.write(
                    "Paste profile URLs (one per line). Press Ctrl-D when done:\n"
                )
            text = sys.stdin.read()

        contacts = parse_contacts(text)
        if options["limit"]:
            contacts = contacts[: options["limit"]]
        if not contacts:
            raise CommandError("No valid LinkedIn profile URLs found.")

        counts = create_sequence_deals(
            campaign, contacts, skip_engaged=not options["include_engaged"],
        )
        if counts["created"]:
            enqueue_send_intro(campaign.pk, delay_seconds=0)

        self.stdout.write(self.style.SUCCESS(
            f"{counts['created']} contact(s) queued for {campaign.name!r} "
            f"({counts['existing']} already in campaign, "
            f"{counts['engaged']} engaged elsewhere)."
        ))