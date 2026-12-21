from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models.deletion import ProtectedError

from curriculum.models import Subject, SyllabusImportBatch, SyllabusNode
from operations.audit import record_audit_log

REQUIRED_CSV_COLUMNS = {
    "module_code",
    "module_title",
    "module_order",
    "sub_module_code",
    "sub_module_title",
    "sub_module_order",
    "slot_weight",
}


@dataclass
class ParsedSubModule:
    code: str
    title: str
    sequence_order: int
    slot_weight: Decimal
    is_co_primary_splittable: bool = True


@dataclass
class ParsedModule:
    code: str
    title: str
    sequence_order: int
    sub_modules: list[ParsedSubModule] = field(default_factory=list)


@dataclass
class IngestionResult:
    ok: bool
    batch: SyllabusImportBatch
    modules: list[ParsedModule] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    created_modules: int = 0
    created_sub_modules: int = 0


def _parse_positive_int(raw, label: str, errors: list[str]) -> int | None:
    try:
        if isinstance(raw, bool):
            raise ValueError("bool not allowed")
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        errors.append(f"{label}: expected positive integer, got {raw!r}.")
        return None
    if val < 1:
        errors.append(f"{label}: must be >= 1, got {val}.")
        return None
    return val


def _parse_slot_weight(raw, label: str, errors: list[str]) -> Decimal | None:
    text = str(raw).strip() if raw is not None else ""
    if not text:
        errors.append(f"{label}: slot_weight is required.")
        return None
    try:
        val = Decimal(text)
    except InvalidOperation:
        errors.append(f"{label}: invalid decimal slot_weight {raw!r}.")
        return None
    if not val.is_finite() or val <= 0:
        errors.append(f"{label}: slot_weight must be a finite number > 0, got {raw!r}.")
        return None
    quantized = val.quantize(Decimal("0.01"))
    if quantized != val:
        errors.append(f"{label}: slot_weight supports at most 2 decimal places, got {raw!r}.")
        return None
    return quantized


def _parse_bool(raw, default: bool = True) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "y"}


def _validate_module_tree(modules: list[ParsedModule], errors: list[str]) -> None:
    if not modules:
        errors.append("Syllabus must contain at least one module.")
        return

    seen_codes: set[str] = set()
    seen_module_orders: set[int] = set()

    for mod in modules:
        if mod.code in seen_codes:
            errors.append(f"Duplicate node code '{mod.code}'.")
        seen_codes.add(mod.code)

        if mod.sequence_order in seen_module_orders:
            errors.append(f"Duplicate module sequence_order {mod.sequence_order} (module '{mod.code}').")
        seen_module_orders.add(mod.sequence_order)

        if not mod.sub_modules:
            errors.append(f"Module '{mod.code}' must contain at least one sub-module.")
            continue

        seen_sub_orders: set[int] = set()
        for sub in mod.sub_modules:
            if sub.code in seen_codes:
                errors.append(f"Duplicate node code '{sub.code}'.")
            seen_codes.add(sub.code)

            if sub.sequence_order in seen_sub_orders:
                errors.append(
                    f"Duplicate sub-module sequence_order {sub.sequence_order} in module '{mod.code}' ('{sub.code}')."
                )
            seen_sub_orders.add(sub.sequence_order)


def parse_syllabus_csv(raw_text: str) -> tuple[list[ParsedModule], list[str], int]:
    errors: list[str] = []
    reader = csv.DictReader(io.StringIO(raw_text.lstrip("\ufeff")))
    if not reader.fieldnames:
        return [], ["CSV file is empty or missing header row."], 0

    normalized_headers = {h.strip() for h in reader.fieldnames if h}
    missing = sorted(REQUIRED_CSV_COLUMNS - normalized_headers)
    if missing:
        return [], [f"Missing required CSV columns: {', '.join(missing)}."], 0

    modules_by_code: dict[str, ParsedModule] = {}
    row_count = 0

    for row_num, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values()):
            continue
        row_count += 1
        row_errors_start = len(errors)

        mod_code = (row.get("module_code") or "").strip()
        mod_title = (row.get("module_title") or "").strip()
        sub_code = (row.get("sub_module_code") or "").strip()
        sub_title = (row.get("sub_module_title") or "").strip()

        if not mod_code or not mod_title:
            errors.append(f"Row {row_num}: module_code and module_title are required.")
        if not sub_code or not sub_title:
            errors.append(f"Row {row_num}: sub_module_code and sub_module_title are required.")

        mod_order = _parse_positive_int(row.get("module_order"), f"Row {row_num} module_order", errors)
        sub_order = _parse_positive_int(row.get("sub_module_order"), f"Row {row_num} sub_module_order", errors)
        weight = _parse_slot_weight(row.get("slot_weight"), f"Row {row_num} slot_weight", errors)
        splittable = _parse_bool(row.get("is_co_primary_splittable"), default=True)

        if len(errors) > row_errors_start:
            continue

        assert mod_order is not None and sub_order is not None and weight is not None
        existing = modules_by_code.get(mod_code)
        if existing is None:
            existing = ParsedModule(code=mod_code, title=mod_title, sequence_order=mod_order)
            modules_by_code[mod_code] = existing
        elif existing.title != mod_title or existing.sequence_order != mod_order:
            errors.append(
                f"Row {row_num}: module '{mod_code}' metadata conflicts with earlier row "
                f"(expected title='{existing.title}', order={existing.sequence_order})."
            )
            continue

        existing.sub_modules.append(
            ParsedSubModule(
                code=sub_code,
                title=sub_title,
                sequence_order=sub_order,
                slot_weight=weight,
                is_co_primary_splittable=splittable,
            )
        )

    modules = sorted(modules_by_code.values(), key=lambda m: (m.sequence_order, m.code))
    for mod in modules:
        mod.sub_modules.sort(key=lambda s: (s.sequence_order, s.code))

    if row_count == 0 and not errors:
        errors.append("CSV file contains no syllabus data rows.")
    elif not errors:
        _validate_module_tree(modules, errors)

    return modules, errors, row_count


def parse_syllabus_json(raw_text: str) -> tuple[list[ParsedModule], list[str], int]:
    errors: list[str] = []
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return [], [f"Invalid JSON: {exc.msg} (line {exc.lineno}, col {exc.colno})."], 0

    if not isinstance(payload, dict) or not isinstance(payload.get("modules"), list):
        return [], ["JSON payload must be an object with a 'modules' list."], 0

    modules: list[ParsedModule] = []
    row_count = 0

    for m_idx, mod_raw in enumerate(payload["modules"], start=1):
        if not isinstance(mod_raw, dict):
            errors.append(f"Module #{m_idx}: expected an object.")
            continue
        mod_code = str(mod_raw.get("code") or "").strip()
        mod_title = str(mod_raw.get("title") or "").strip()
        if not mod_code or not mod_title:
            errors.append(f"Module #{m_idx}: 'code' and 'title' are required.")
        mod_order = _parse_positive_int(mod_raw.get("sequence_order"), f"Module #{m_idx} sequence_order", errors)

        sub_list_raw = mod_raw.get("sub_modules")
        if not isinstance(sub_list_raw, list):
            errors.append(f"Module #{m_idx} ('{mod_code}'): 'sub_modules' must be a list.")
            continue

        parsed_subs: list[ParsedSubModule] = []
        for s_idx, sub_raw in enumerate(sub_list_raw, start=1):
            row_count += 1
            if not isinstance(sub_raw, dict):
                errors.append(f"Module '{mod_code}' sub-module #{s_idx}: expected an object.")
                continue
            sub_err_start = len(errors)
            sub_code = str(sub_raw.get("code") or "").strip()
            sub_title = str(sub_raw.get("title") or "").strip()
            if not sub_code or not sub_title:
                errors.append(f"Module '{mod_code}' sub-module #{s_idx}: 'code' and 'title' are required.")
            sub_order = _parse_positive_int(
                sub_raw.get("sequence_order"),
                f"Module '{mod_code}' sub-module #{s_idx} sequence_order",
                errors,
            )
            weight = _parse_slot_weight(
                sub_raw.get("slot_weight"),
                f"Module '{mod_code}' sub-module #{s_idx} slot_weight",
                errors,
            )
            splittable = _parse_bool(sub_raw.get("is_co_primary_splittable"), default=True)
            if len(errors) == sub_err_start and sub_order is not None and weight is not None:
                parsed_subs.append(
                    ParsedSubModule(
                        code=sub_code,
                        title=sub_title,
                        sequence_order=sub_order,
                        slot_weight=weight,
                        is_co_primary_splittable=splittable,
                    )
                )

        if mod_code and mod_title and mod_order is not None:
            parsed_subs.sort(key=lambda s: (s.sequence_order, s.code))
            modules.append(
                ParsedModule(
                    code=mod_code,
                    title=mod_title,
                    sequence_order=mod_order,
                    sub_modules=parsed_subs,
                )
            )

    modules.sort(key=lambda m: (m.sequence_order, m.code))
    if not errors:
        _validate_module_tree(modules, errors)

    return modules, errors, row_count


def ingest_syllabus(
    *,
    subject: Subject,
    raw_content: str,
    source_format: str,
    source_filename: str = "",
    uploaded_by=None,
    commit: bool = True,
    replace_existing: bool = False,
) -> IngestionResult:
    """Validate and optionally commit a hierarchical CSV/JSON syllabus for `subject`."""
    fmt = source_format.upper()
    if fmt == SyllabusImportBatch.SourceFormat.CSV:
        modules, errors, row_count = parse_syllabus_csv(raw_content)
    elif fmt == SyllabusImportBatch.SourceFormat.JSON:
        modules, errors, row_count = parse_syllabus_json(raw_content)
    else:
        batch = SyllabusImportBatch.objects.create(
            subject=subject,
            uploaded_by=uploaded_by if getattr(uploaded_by, "is_authenticated", False) else None,
            source_format=fmt[:10],
            source_filename=source_filename,
            status=SyllabusImportBatch.Status.FAILED,
            row_count=0,
            error_report=[f"Unsupported source format '{source_format}'. Use CSV or JSON."],
        )
        return IngestionResult(ok=False, batch=batch, errors=batch.error_report)

    if not errors and commit and not replace_existing and subject.syllabus_nodes.exists():
        errors.append(
            f"Subject '{subject.code}' already has syllabus nodes. Enable 'replace_existing' or use a new syllabus_version."
        )

    actor = uploaded_by if getattr(uploaded_by, "is_authenticated", False) else None

    if errors:
        batch = SyllabusImportBatch.objects.create(
            subject=subject,
            uploaded_by=actor,
            source_format=fmt,
            source_filename=source_filename,
            status=SyllabusImportBatch.Status.FAILED,
            row_count=row_count,
            error_report=errors,
        )
        return IngestionResult(ok=False, batch=batch, modules=modules, errors=errors)

    if not commit:
        batch = SyllabusImportBatch.objects.create(
            subject=subject,
            uploaded_by=actor,
            source_format=fmt,
            source_filename=source_filename,
            status=SyllabusImportBatch.Status.VALIDATED,
            row_count=row_count,
            error_report=[],
        )
        return IngestionResult(ok=True, batch=batch, modules=modules)

    created_modules = 0
    created_sub_modules = 0
    try:
        with transaction.atomic():
            if replace_existing:
                subject.syllabus_nodes.all().delete()

            for mod in modules:
                mod_node = SyllabusNode.objects.create(
                    subject=subject,
                    parent=None,
                    node_type=SyllabusNode.NodeType.MODULE,
                    code=mod.code,
                    title=mod.title,
                    sequence_order=mod.sequence_order,
                    slot_weight=None,
                )
                created_modules += 1
                for sub in mod.sub_modules:
                    SyllabusNode.objects.create(
                        subject=subject,
                        parent=mod_node,
                        node_type=SyllabusNode.NodeType.SUB_MODULE,
                        code=sub.code,
                        title=sub.title,
                        sequence_order=sub.sequence_order,
                        slot_weight=sub.slot_weight,
                        is_co_primary_splittable=sub.is_co_primary_splittable,
                    )
                    created_sub_modules += 1

            batch = SyllabusImportBatch.objects.create(
                subject=subject,
                uploaded_by=actor,
                source_format=fmt,
                source_filename=source_filename,
                status=SyllabusImportBatch.Status.COMMITTED,
                row_count=row_count,
                error_report=[],
            )
            record_audit_log(
                actor=actor,
                action="SYLLABUS_IMPORTED",
                entity_type="Subject",
                entity_id=subject.pk,
                old_value={},
                new_value={
                    "subject": subject.code,
                    "format": fmt,
                    "modules": created_modules,
                    "sub_modules": created_sub_modules,
                    "replace_existing": replace_existing,
                },
                reason=f"Imported syllabus from {source_filename or fmt}",
            )
    except ProtectedError:
        err = [
            f"Cannot replace syllabus for '{subject.code}' because existing nodes are referenced by scheduled slots. "
            "Create a new syllabus_version instead."
        ]
        batch = SyllabusImportBatch.objects.create(
            subject=subject,
            uploaded_by=actor,
            source_format=fmt,
            source_filename=source_filename,
            status=SyllabusImportBatch.Status.FAILED,
            row_count=row_count,
            error_report=err,
        )
        return IngestionResult(ok=False, batch=batch, modules=modules, errors=err)

    return IngestionResult(
        ok=True,
        batch=batch,
        modules=modules,
        created_modules=created_modules,
        created_sub_modules=created_sub_modules,
    )
