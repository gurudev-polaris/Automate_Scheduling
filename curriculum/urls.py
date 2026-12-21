from django.urls import path

from .views import SyllabusImportView

app_name = "curriculum"

urlpatterns = [
    path("import/", SyllabusImportView.as_view(), name="syllabus-import"),
]
