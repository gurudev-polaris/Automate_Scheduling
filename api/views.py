from __future__ import annotations

from datetime import date

from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from academics.models import Mentor, Room, Section, Semester
from accounts.models import User
from operations.models import EventOverride, PendingReprojection, WebhookEndpoint
from operations.services import (
    ConflictError,
    ImmutableSlotError,
    ScheduleOperationError,
    StalePreviewError,
    confirm_bulk_reprojection,
    confirm_weekly_split,
    edit_slot_manually,
    insert_event_override,
    mark_slot_delivered,
    preview_bulk_reprojection,
    resolve_slot_leave,
)
from scheduling.access import scope_slots
from scheduling.models import FacultyMapping, ScheduleSlot
from scheduling.services.analytics import get_progress_report

from .permissions import IsAdminRole, IsOpsOrAdmin, IsStaffAcademic
from .serializers import (
    CoPrimaryConfirmSerializer,
    DeliverSlotRequestSerializer,
    EventOverrideCreateSerializer,
    EventOverrideSerializer,
    LeaveResolveRequestSerializer,
    ManualEditRequestSerializer,
    PendingReprojectionSerializer,
    ReprojectionPreviewRequestSerializer,
    ScheduleSlotSerializer,
    SemesterSerializer,
    WebhookEndpointSerializer,
)


def _domain_error_response(exc: Exception) -> Response:
    if isinstance(exc, PermissionDenied):
        return Response({"detail": str(exc)}, status=status.HTTP_403_FORBIDDEN)
    if isinstance(exc, (ConflictError, StalePreviewError)):
        return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
    if isinstance(exc, ImmutableSlotError):
        return Response({"detail": str(exc)}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
    return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class SemesterViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Semester.objects.select_related("campus", "batch").all()
    serializer_class = SemesterSerializer
    permission_classes = [IsAuthenticated]


class ScheduleSlotViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = ScheduleSlotSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = ScheduleSlot.objects.select_related(
            "section", "subject", "assigned_mentor", "room"
        ).prefetch_related("allocations__syllabus_node")
        qs = scope_slots(self.request.user, qs)
        params = self.request.query_params
        if params.get("semester"):
            qs = qs.filter(semester_id=params["semester"])
        if params.get("section"):
            qs = qs.filter(section_id=params["section"])
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("date"):
            qs = qs.filter(date=params["date"])
        return qs.order_by("date", "start_minute", "section__code")

    @extend_schema(request=LeaveResolveRequestSerializer, responses=ScheduleSlotSerializer)
    @action(detail=True, methods=["post"], url_path="resolve-leave", permission_classes=[IsOpsOrAdmin])
    def resolve_leave(self, request, pk=None):
        slot = self.get_object()
        ser = LeaveResolveRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        sec_mentor = (
            get_object_or_404(Mentor, pk=ser.validated_data["secondary_mentor_id"])
            if ser.validated_data.get("secondary_mentor_id")
            else None
        )
        host_slot = (
            get_object_or_404(ScheduleSlot, pk=ser.validated_data["host_slot_id"])
            if ser.validated_data.get("host_slot_id")
            else None
        )
        try:
            result = resolve_slot_leave(
                slot,
                actor=request.user,
                mode=ser.validated_data["mode"],
                secondary_mentor=sec_mentor,
                host_slot=host_slot,
                reason=ser.validated_data.get("reason", ""),
            )
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        slot.refresh_from_db()
        return Response(
            {
                "mode_applied": result.mode_applied,
                "warnings": result.warnings,
                "overflow": result.overflow,
                "slot": ScheduleSlotSerializer(slot).data,
            }
        )

    @extend_schema(request=ManualEditRequestSerializer, responses=ScheduleSlotSerializer)
    @action(detail=True, methods=["post"], url_path="manual-edit", permission_classes=[IsOpsOrAdmin])
    def manual_edit(self, request, pk=None):
        slot = self.get_object()
        ser = ManualEditRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        kwargs = {"actor": request.user, "reason": ser.validated_data["reason"]}
        if "assigned_mentor_id" in ser.validated_data:
            kwargs["assigned_mentor"] = ser.validated_data["assigned_mentor_id"]
        if "room_id" in ser.validated_data:
            kwargs["room"] = ser.validated_data["room_id"]
        if "notes" in ser.validated_data:
            kwargs["notes"] = ser.validated_data["notes"]
        try:
            updated = edit_slot_manually(slot, **kwargs)
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        return Response(ScheduleSlotSerializer(updated).data)

    @extend_schema(request=DeliverSlotRequestSerializer, responses=ScheduleSlotSerializer)
    @action(detail=True, methods=["post"], url_path="deliver", permission_classes=[IsStaffAcademic])
    def deliver(self, request, pk=None):
        slot = self.get_object()
        ser = DeliverSlotRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            updated = mark_slot_delivered(
                slot,
                actor=request.user,
                delivered_topic_ids=ser.validated_data.get("topic_ids") or None,
            )
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        return Response(ScheduleSlotSerializer(updated).data)


class EventOverrideViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = EventOverride.objects.all().order_by("-created_at")
    serializer_class = EventOverrideSerializer
    permission_classes = [IsAuthenticated]

    @extend_schema(request=EventOverrideCreateSerializer, responses=EventOverrideSerializer)
    def create(self, request):
        perm = IsOpsOrAdmin()
        if not perm.has_permission(request, self):
            return Response({"detail": "Forbidden."}, status=status.HTTP_403_FORBIDDEN)
        ser = EventOverrideCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        semester = get_object_or_404(Semester, pk=data["semester_id"])
        sections = list(Section.objects.filter(semester=semester, id__in=data["section_ids"]))
        speaker = get_object_or_404(Mentor, pk=data["speaker_mentor_id"]) if data.get("speaker_mentor_id") else None
        room = get_object_or_404(Room, pk=data["room_id"]) if data.get("room_id") else None
        try:
            result = insert_event_override(
                semester=semester,
                title=data["title"],
                event_type=data["event_type"],
                target_date=data["date"],
                start_minute=data["start_minute"],
                end_minute=data["end_minute"],
                affected_sections=sections,
                actor=request.user,
                speaker_name=data.get("speaker_name", ""),
                speaker_mentor=speaker,
                room=room,
            )
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        return Response(
            {
                "event": EventOverrideSerializer(result.event).data,
                "cancelled_slot_ids": result.cancelled_slot_ids,
                "event_slot_ids": result.event_slot_ids,
                "overflow": result.overflow,
                "sync_break_warnings": result.sync_break_warnings,
            },
            status=status.HTTP_201_CREATED,
        )


class ReprojectionPreviewAPIView(APIView):
    permission_classes = [IsOpsOrAdmin]

    @extend_schema(request=ReprojectionPreviewRequestSerializer, responses=PendingReprojectionSerializer)
    def post(self, request):
        ser = ReprojectionPreviewRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        semester = get_object_or_404(Semester, pk=ser.validated_data["semester_id"])
        try:
            pending = preview_bulk_reprojection(
                semester=semester,
                trigger_type=ser.validated_data["trigger_type"],
                change_spec=ser.validated_data["change_spec"],
                actor=request.user,
            )
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        return Response(PendingReprojectionSerializer(pending).data, status=status.HTTP_201_CREATED)


class ReprojectionConfirmAPIView(APIView):
    permission_classes = [IsAdminRole]

    @extend_schema(responses=PendingReprojectionSerializer)
    def post(self, request, pk: int):
        pending = get_object_or_404(PendingReprojection, pk=pk)
        try:
            committed = confirm_bulk_reprojection(pending, actor=request.user)
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        return Response(PendingReprojectionSerializer(committed).data)


class CoPrimaryConfirmAPIView(APIView):
    permission_classes = [IsStaffAcademic]

    @extend_schema(request=CoPrimaryConfirmSerializer)
    def post(self, request, mapping_id: int):
        mapping = get_object_or_404(FacultyMapping, pk=mapping_id)
        ser = CoPrimaryConfirmSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        raw_assignments = {int(k): v for k, v in ser.validated_data["assignments"].items()}
        try:
            plan = confirm_weekly_split(
                mapping,
                ser.validated_data["week_date"],
                raw_assignments,
                actor=request.user,
                notes=ser.validated_data.get("notes", ""),
            )
        except (ScheduleOperationError, PermissionDenied) as exc:
            return _domain_error_response(exc)
        return Response({"plan_id": plan.pk, "status": plan.status, "week_start_date": plan.week_start_date.isoformat()})


class ProgressReportAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, semester_id: int):
        semester = get_object_or_404(Semester, pk=semester_id)
        as_of_raw = request.query_params.get("as_of")
        as_of = date.fromisoformat(as_of_raw) if as_of_raw else None
        sec_id = request.user.student_section_id if request.user.role == User.Role.STUDENT else (
            int(request.query_params["section"]) if request.query_params.get("section", "").isdigit() else None
        )
        report = get_progress_report(semester, as_of_date=as_of, section_id=sec_id)
        return Response(
            {
                "semester_id": semester.pk,
                "as_of_date": report["as_of_date"].isoformat(),
                "overall": {k: str(v) if not isinstance(v, bool) else v for k, v in report["overall"].items()},
                "by_section": [
                    {k: str(v) if not isinstance(v, (bool, int, str)) else v for k, v in r.items()}
                    for r in report["by_section"]
                ],
                "by_subject": [
                    {k: str(v) if not isinstance(v, (bool, int, str)) else v for k, v in r.items()}
                    for r in report["by_subject"]
                ],
            }
        )


class WebhookEndpointViewSet(viewsets.ModelViewSet):
    queryset = WebhookEndpoint.objects.all().order_by("name")
    serializer_class = WebhookEndpointSerializer
    permission_classes = [IsAdminRole]
