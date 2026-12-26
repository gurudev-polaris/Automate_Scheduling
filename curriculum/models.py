from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from core.models import TimeStampedModel


class Subject(TimeStampedModel):
    code = models.CharField(max_length=25)
    name = models.CharField(max_length=140)
    syllabus_version = models.CharField(max_length=30, default="v1")
    default_slot_weight = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    requires_lab = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code", "syllabus_version"]
        constraints = [
            models.UniqueConstraint(
                fields=["code", "syllabus_version"],
                name="uniq_subject_code_version",
            ),
            models.CheckConstraint(
                condition=Q(default_slot_weight__gt=0),
                name="subject_default_weight_gt_zero",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.code} ({self.syllabus_version}) - {self.name}"


class SyllabusNode(TimeStampedModel):
    class NodeType(models.TextChoices):
        MODULE = "MODULE", "Module"
        SUB_MODULE = "SUB_MODULE", "Sub-module"

    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="syllabus_nodes")
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
    )
    node_type = models.CharField(max_length=15, choices=NodeType.choices)
    code = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    sequence_order = models.PositiveIntegerField()
    slot_weight = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    is_co_primary_splittable = models.BooleanField(default=True)

    class Meta:
        ordering = ["subject", "node_type", "sequence_order"]
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "code"],
                name="uniq_syllabus_subject_code",
            ),
            models.UniqueConstraint(
                fields=["subject", "sequence_order"],
                condition=Q(parent__isnull=True),
                name="uniq_syllabus_module_order",
            ),
            models.UniqueConstraint(
                fields=["parent", "sequence_order"],
                condition=Q(parent__isnull=False),
                name="uniq_syllabus_submodule_order",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(node_type="MODULE") & Q(parent__isnull=True) & Q(slot_weight__isnull=True))
                    | (
                        Q(node_type="SUB_MODULE")
                        & Q(parent__isnull=False)
                        & Q(slot_weight__isnull=False)
                        & Q(slot_weight__gt=0)
                    )
                ),
                name="syllabus_node_hierarchy_and_weight_valid",
            ),
            models.CheckConstraint(
                condition=Q(sequence_order__gte=1),
                name="syllabus_sequence_order_gte_1",
            ),
        ]
        indexes = [
            models.Index(fields=["subject", "node_type", "sequence_order"], name="idx_syllabus_subj_type_ord"),
        ]

    def clean(self):
        super().clean()
        if self.node_type == self.NodeType.MODULE:
            if self.parent is not None:
                raise ValidationError({"parent": "MODULE nodes cannot have a parent."})
            if self.slot_weight is not None:
                raise ValidationError({"slot_weight": "MODULE slot_weight is computed from its sub-modules."})
        elif self.node_type == self.NodeType.SUB_MODULE:
            if self.parent is None:
                raise ValidationError({"parent": "SUB_MODULE nodes must belong to a MODULE parent."})
            if self.parent.node_type != self.NodeType.MODULE:
                raise ValidationError({"parent": "SUB_MODULE parent must be a MODULE (max hierarchy depth = 2)."})
            if self.parent.subject_id != self.subject_id:
                raise ValidationError({"parent": "SUB_MODULE parent must belong to the same Subject."})
            if self.slot_weight is None or self.slot_weight <= 0:
                raise ValidationError({"slot_weight": "SUB_MODULE slot_weight must be > 0."})

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        weight = f" [{self.slot_weight}]" if self.slot_weight is not None else ""
        return f"{self.subject.code} {self.code}: {self.title}{weight}"


class SyllabusImportBatch(models.Model):
    class SourceFormat(models.TextChoices):
        CSV = "CSV", "CSV"
        JSON = "JSON", "JSON"

    class Status(models.TextChoices):
        VALIDATED = "VALIDATED", "Validated"
        COMMITTED = "COMMITTED", "Committed"
        FAILED = "FAILED", "Failed"

    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="import_batches")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="syllabus_imports",
    )
    source_format = models.CharField(max_length=10, choices=SourceFormat.choices)
    source_filename = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=15, choices=Status.choices)
    row_count = models.PositiveIntegerField(default=0)
    error_report = models.JSONField(default=list, blank=True)
    raw_content = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name_plural = "Syllabus import batches"

    def __str__(self) -> str:
        return f"{self.subject.code} ({self.source_format}) - {self.status}"
