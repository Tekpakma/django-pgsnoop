import json

from django.core.management.base import CommandError
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count, Min, Q
from django.db.models.functions import Now

from pgsnoop.management.base import IndexCommand
from pgsnoop.models import OutboxEvent, RelatedEvent, SearchDocument
from pgsnoop.outbox import lag


def _seconds(age):
    return round(max(0.0, age.total_seconds()), 3) if age is not None else None


class Command(IndexCommand):
    help = "Report per-model index versions, backlog and retry state for operators."

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument("--json", action="store_true", help="Print a JSON report.")
        parser.add_argument(
            "--max-lag",
            type=float,
            default=None,
            metavar="SECONDS",
            help="Exit with status 1 when the oldest due outbox work is older than this.",
        )

    def handle(self, *args, **options):
        using = options["database"]
        report = {}
        for model, index in self.registrations(options["models"]):
            label = model._meta.label_lower
            versions = dict(
                SearchDocument.objects.using(using)
                .filter(content_type=label)
                .values_list("schema_version")
                .annotate(total=Count("pk"))
                .order_by("schema_version")
            )
            queue = (
                OutboxEvent.objects.using(using)
                .filter(content_type=label)
                .aggregate(
                    pending=Count("pk"),
                    due=Count("pk", filter=Q(available_at__lte=Now())),
                    failed=Count("pk", filter=Q(attempts__gt=0)),
                    next_attempt=Min("available_at"),
                    oldest_pending_age=Now() - Min("queued_at"),
                )
            )
            age = queue.pop("oldest_pending_age")
            queue["oldest_pending_age_seconds"] = _seconds(age)
            related = (
                RelatedEvent.objects.using(using)
                .filter(content_type=label)
                .aggregate(pending=Count("pk"), oldest=Now() - Min("queued_at"))
            )
            queue["related_pending"] = related["pending"]
            queue["oldest_related_age_seconds"] = _seconds(related["oldest"])
            report[label] = {
                "expected_version": index.schema_version,
                "versions": versions,
                **queue,
            }
            if not options["json"]:
                self.stdout.write(
                    f"{label} expected_version={index.schema_version} versions={versions} {queue}"
                )
        if options["json"]:
            self.stdout.write(json.dumps(report, cls=DjangoJSONEncoder, sort_keys=True))
        if options["max_lag"] is not None:
            oldest = lag(using=using, content_types=set(report)).oldest_seconds
            if oldest is not None and oldest > options["max_lag"]:
                raise CommandError(
                    f"Outbox lag {oldest:.0f} s exceeds --max-lag {options['max_lag']:g} s."
                )
