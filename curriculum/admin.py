from django.contrib import admin

from .models import Subject, SyllabusImportBatch, SyllabusNode


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "syllabus_version", "default_slot_weight", "requires_lab", "is_active")
    list_filter = ("requires_lab", "is_active", "syllabus_version")
    search_fields = ("code", "name")


@admin.register(SyllabusNode)
class SyllabusNodeAdmin(admin.ModelAdmin):
    list_display = ("subject", "node_type", "code", "title", "parent", "sequence_order", "slot_weight")
    list_filter = ("subject", "node_type")
    search_fields = ("code", "title")


@admin.register(SyllabusImportBatch)
class SyllabusImportBatchAdmin(admin.ModelAdmin):
    list_display = ("subject", "source_format", "source_filename", "status", "row_count", "uploaded_by", "created_at")
    list_filter = ("source_format", "status")
    readonly_fields = ("created_at",)
