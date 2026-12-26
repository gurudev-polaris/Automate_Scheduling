from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from accounts.models import User
from accounts.permissions import RoleRequiredMixin
from curriculum.forms import SyllabusImportForm
from curriculum.models import SyllabusImportBatch
from curriculum.services.ingestion import ingest_syllabus


class SyllabusImportView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.ADMIN, User.Role.ACADEMIC_OPS)
    template_name = "curriculum/syllabus_import.html"

    def get(self, request):
        form = SyllabusImportForm()
        recent_batches = SyllabusImportBatch.objects.select_related("subject", "uploaded_by")[:10]
        return render(
            request,
            self.template_name,
            {"form": form, "recent_batches": recent_batches},
        )

    def post(self, request):
        form = SyllabusImportForm(request.POST, request.FILES)
        result = None
        if form.is_valid():
            uploaded = form.cleaned_data["syllabus_file"]
            try:
                raw_text = uploaded.read().decode("utf-8")
            except UnicodeDecodeError:
                form.add_error("syllabus_file", "File must be UTF-8 encoded text.")
            else:
                result = ingest_syllabus(
                    subject=form.cleaned_data["subject"],
                    raw_content=raw_text,
                    source_format=form.cleaned_data["source_format"],
                    source_filename=uploaded.name,
                    uploaded_by=request.user,
                    commit=not form.cleaned_data["dry_run"],
                    replace_existing=form.cleaned_data["replace_existing"],
                )
                if result is not None and result.batch is not None:
                    result.batch.raw_content = raw_text
                    result.batch.save(update_fields=["raw_content"])
        recent_batches = SyllabusImportBatch.objects.select_related("subject", "uploaded_by")[:10]
        return render(
            request,
            self.template_name,
            {"form": form, "result": result, "recent_batches": recent_batches},
        )


class SyllabusCommitBatchView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.ADMIN, User.Role.ACADEMIC_OPS)

    def post(self, request, pk: int):
        batch = get_object_or_404(SyllabusImportBatch.objects.select_related("subject"), pk=pk)
        if batch.status != SyllabusImportBatch.Status.VALIDATED:
            messages.warning(request, f"Batch #{batch.pk} ({batch.subject.code}) is already {batch.status}.")
            return redirect(reverse("curriculum:syllabus-import"))
        if not batch.raw_content:
            messages.error(
                request,
                f"Batch #{batch.pk} ({batch.subject.code}) was validated before 1-click upload was enabled — please re-upload the CSV once with 'Validate only' unchecked.",
            )
            return redirect(reverse("curriculum:syllabus-import"))

        replace_existing = request.POST.get("replace_existing") == "on"
        result = ingest_syllabus(
            subject=batch.subject,
            raw_content=batch.raw_content,
            source_format=batch.source_format,
            source_filename=batch.source_filename,
            uploaded_by=request.user,
            commit=True,
            replace_existing=replace_existing,
        )
        if result.ok:
            if result.batch is not None:
                result.batch.raw_content = batch.raw_content
                result.batch.save(update_fields=["raw_content"])
            messages.success(
                request,
                f"Saved {batch.subject.code}: {result.created_modules} module(s), "
                f"{result.created_sub_modules} sub-module(s). Now visible in Setup -> Syllabi.",
            )
        else:
            messages.error(request, f"Failed to commit {batch.subject.code}: {'; '.join(result.errors)}")
        return redirect(reverse("curriculum:syllabus-import"))
