from django.urls import path

from .views import SyllabusCommitBatchView, SyllabusImportView

app_name = "curriculum"

urlpatterns = [
    path("import/", SyllabusImportView.as_view(), name="syllabus-import"),
    path("import/<int:pk>/commit/", SyllabusCommitBatchView.as_view(), name="syllabus-commit"),
]
