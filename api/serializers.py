from rest_framework import serializers

from academics.models import Semester
from operations.models import EventOverride, PendingReprojection, WebhookEndpoint
from scheduling.models import ScheduleSlot, SlotTopicAllocation


class SemesterSerializer(serializers.ModelSerializer):
    campus_code = serializers.CharField(source="campus.code", read_only=True)
    batch_code = serializers.CharField(source="batch.code", read_only=True)

    class Meta:
        model = Semester
        fields = [
            "id",
            "label",
            "number",
            "campus",
            "campus_code",
            "batch",
            "batch_code",
            "is_active",
            "schedule_version",
        ]


class SlotTopicAllocationSerializer(serializers.ModelSerializer):
    syllabus_code = serializers.CharField(source="syllabus_node.code", read_only=True)
    syllabus_title = serializers.CharField(source="syllabus_node.title", read_only=True)

    class Meta:
        model = SlotTopicAllocation
        fields = [
            "id",
            "syllabus_node",
            "syllabus_code",
            "syllabus_title",
            "allocated_weight",
            "sequence_in_slot",
            "part_index",
            "part_total",
            "is_delivered",
        ]


class ScheduleSlotSerializer(serializers.ModelSerializer):
    section_code = serializers.CharField(source="section.code", read_only=True)
    subject_code = serializers.CharField(source="subject.code", read_only=True, default=None)
    mentor_name = serializers.CharField(source="assigned_mentor.full_name", read_only=True, default=None)
    room_code = serializers.CharField(source="room.code", read_only=True, default=None)
    allocations = SlotTopicAllocationSerializer(many=True, read_only=True)

    class Meta:
        model = ScheduleSlot
        fields = [
            "id",
            "date",
            "slot_index",
            "start_time",
            "end_time",
            "start_minute",
            "end_minute",
            "duration_weight",
            "semester",
            "section",
            "section_code",
            "subject",
            "subject_code",
            "assigned_mentor",
            "mentor_name",
            "mentor_assignment_role",
            "room",
            "room_code",
            "status",
            "merged_into_slot",
            "sync_batch_id",
            "notes",
            "version",
            "allocations",
        ]


class LeaveResolveRequestSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=["SWAP", "MERGE", "AUTO"], default="AUTO")
    secondary_mentor_id = serializers.IntegerField(required=False, allow_null=True)
    host_slot_id = serializers.IntegerField(required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class ManualEditRequestSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=1)
    assigned_mentor_id = serializers.IntegerField(required=False, allow_null=True)
    room_id = serializers.IntegerField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True)


class DeliverSlotRequestSerializer(serializers.Serializer):
    topic_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=True,
    )


class EventOverrideCreateSerializer(serializers.Serializer):
    semester_id = serializers.IntegerField()
    title = serializers.CharField(max_length=160)
    event_type = serializers.ChoiceField(choices=EventOverride.EventType.choices)
    date = serializers.DateField()
    start_minute = serializers.IntegerField(min_value=0, max_value=1439)
    end_minute = serializers.IntegerField(min_value=1, max_value=1440)
    section_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)
    speaker_name = serializers.CharField(required=False, allow_blank=True, default="")
    speaker_mentor_id = serializers.IntegerField(required=False, allow_null=True)
    room_id = serializers.IntegerField(required=False, allow_null=True)


class EventOverrideSerializer(serializers.ModelSerializer):
    class Meta:
        model = EventOverride
        fields = [
            "id",
            "semester",
            "title",
            "event_type",
            "date",
            "end_date",
            "start_minute",
            "end_minute",
            "speaker_name",
            "speaker_mentor",
            "room",
            "status",
            "impact_summary",
            "created_at",
        ]


class ReprojectionPreviewRequestSerializer(serializers.Serializer):
    semester_id = serializers.IntegerField()
    trigger_type = serializers.ChoiceField(choices=PendingReprojection.TriggerType.choices)
    change_spec = serializers.JSONField()


class PendingReprojectionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PendingReprojection
        fields = [
            "id",
            "semester",
            "trigger_type",
            "base_semester_version",
            "change_spec",
            "diff_preview",
            "overflow_count",
            "status",
            "created_at",
            "expires_at",
        ]


class CoPrimaryConfirmSerializer(serializers.Serializer):
    week_date = serializers.DateField()
    assignments = serializers.DictField(child=serializers.ChoiceField(choices=["INTERNAL", "EXTERNAL"]))
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class WebhookEndpointSerializer(serializers.ModelSerializer):
    class Meta:
        model = WebhookEndpoint
        fields = ["id", "name", "target_url", "secret", "event_types", "is_active", "created_at"]
        extra_kwargs = {"secret": {"write_only": True}}
