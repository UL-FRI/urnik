"""Incremental, semester-scoped Studis cycle refresh; never rebuilds schedules."""

import hashlib
import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import LectureType, Subject
from timetable.models import TimetableSet


STUDIS_TYPES = {1: "P", 2: "AV", 3: "LV", 4: "SEM", 7: "P", 8: "lab."}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _offering_id(value):
    return str(value).split("-")[-1].strip()


def refresh_cycle_source(timetable_set, year, semester, *, subject_codes=None, actor=None, client=None):
    """Fetch the complete source first, then reconcile each selected course atomically."""
    from friprosveta.models import CycleReconciliationSettings
    if CycleReconciliationSettings.objects.filter(timetable_set=timetable_set).exclude(
        year=int(year), semester=int(semester)
    ).exists():
        raise ValueError(_("The timetable set is bound to another Studis academic year/semester."))
    if client is None:
        from friprosveta.studis import Najave
        client = Najave(str(year), cached=False)
    offerings = client.get_izvajanja()
    cycles = client.get_predmeti_cikli()
    if not isinstance(offerings, list) or not isinstance(cycles, list):
        raise ValueError(_("Studis returned an incomplete teaching-announcement response."))
    allowed_offerings = {}
    for offering in offerings:
        if int(offering["semester"]) == int(semester):
            allowed_offerings[_offering_id(offering["id"])] = str(offering["sifra_predmeta"])
    selected = set(subject_codes) if subject_codes is not None else set(allowed_offerings.values())
    if selected - set(allowed_offerings.values()):
        raise ValueError(_("No Studis offering for the selected course/year/semester: {}").format(
            ", ".join(sorted(selected - set(allowed_offerings.values()))),
        ))
    selected &= set(Subject.objects.filter(code__in=selected).values_list("code", flat=True))
    totals = defaultdict(lambda: defaultdict(Decimal))
    managers = defaultdict(set)
    seen_offerings = set()
    for course in cycles:
        offering_id = _offering_id(course["izvajanje_id"])
        if offering_id not in allowed_offerings or allowed_offerings[offering_id] not in selected:
            continue
        code = str(course["predmet_sifra"])
        if code != allowed_offerings[offering_id] or offering_id in seen_offerings:
            raise ValueError(_("Studis returned an inconsistent or duplicate offering."))
        seen_offerings.add(offering_id)
        for entry in course["izvajalci"]:
            teaching_type = int(entry["tip_izvajanja"]["id"])
            if teaching_type == 7:  # Nosilec: the Studis course holder.
                managers[code].add(str(entry["delavec_sifra"]))
            kind = STUDIS_TYPES.get(teaching_type)
            if kind is None:
                continue
            style_data = entry.get("cikli_dvojni")
            style = int(style_data["id"]) if style_data else 1
            if style not in (1, 2, 3):
                raise ValueError(_("Unknown Studis instruction style."))
            try:
                amount = Decimal(str(entry["cikli_stevilo"]))
            except InvalidOperation as error:
                raise ValueError(_("Invalid Studis cycle count.")) from error
            if (not amount.is_finite() or amount < 0 or amount > Decimal("999999999999999.999")
                or amount != amount.quantize(Decimal(".001"))):
                raise ValueError(_("Studis cycle counts must be nonnegative with at most three decimal places."))
            if teaching_type == 7 and amount == 0:
                continue  # A holder need not have any lecture teaching credits.
            totals[code][(str(entry["delavec_sifra"]), kind, style)] += amount
    # A missing source record is not treated as a zero entitlement. An explicit
    # offering with an empty izvajalci list is the authoritative zero case.
    missing = {oid for oid, code in allowed_offerings.items() if code in selected} - seen_offerings
    if missing:
        raise ValueError(_("Studis cycle response is missing offering(s): {}").format(", ".join(sorted(missing))))
    lecture_types = dict(LectureType.objects.values_list("short_name", "pk"))
    unknown_types = {kind for entries in totals.values() for _teacher, kind, _style in entries} - set(lecture_types)
    if unknown_types:
        raise ValueError(_("Missing local lecture types: {}").format(", ".join(sorted(unknown_types))))
    snapshots = []
    with transaction.atomic():
        TimetableSet.objects.select_for_update().get(pk=timetable_set.pk)
        for code in sorted(selected):
            normalized = [
                {"teacher": teacher, "type": kind, "style": style, "cycles": format(amount.normalize(), "f")}
                for (teacher, kind, style), amount in sorted(totals[code].items())
            ]
            manager_codes = sorted(managers[code])
            revision = digest({"year": int(year), "semester": int(semester),
                               "entries": normalized, "manager_codes": manager_codes})
            current = list(TeacherSubjectCycles.objects.select_for_update().filter(
                timetable_set=timetable_set, subject_code=code,
            ).order_by("pk"))
            by_key = defaultdict(list)
            for row in current:
                key = (row.teacher_code, row.lecture_type, row.instruction_type or 1)
                by_key[key].append(row)
            latest = CycleSourceSnapshot.objects.filter(
                timetable_set=timetable_set, subject_code=code,
            ).first()
            if latest is None or latest.revision != revision:
                latest = CycleSourceSnapshot.objects.create(
                    timetable_set=timetable_set, subject_code=code, year=year, semester=semester,
                    revision=revision, entries=normalized, manager_codes=manager_codes, imported_by=actor,
                    previous_entries=[{
                        "id": row.pk, "teacher": row.teacher_code, "lecture_type": row.lecture_type,
                        "style": row.instruction_type, "cycles": str(row.cycles),
                        "on_site": str(row.cycles_on_site) if row.cycles_on_site is not None else None,
                        "comment": row.comment,
                    } for row in current],
                )
            else:
                latest.checked_at = timezone.now()
                latest.save(update_fields=("checked_at",))
            desired = {
                (teacher, lecture_types[kind], style): amount
                for (teacher, kind, style), amount in totals[code].items()
            }
            for key in sorted(set(by_key) | set(desired)):
                existing = by_key.get(key, [])
                row = existing[0] if existing else None
                if row is None:
                    row = TeacherSubjectCycles(
                        timetable_set=timetable_set, subject_code=code, teacher_code=key[0],
                        lecture_type=key[1], instruction_type=key[2],
                    )
                amount = desired.get(key, Decimal(0))
                row.source_warning = ""
                if len(existing) > 1:
                    # Old imports stored split billing entries separately. Keep
                    # their identities/comments, but store the authoritative
                    # Studis aggregate once so they cannot be counted twice.
                    if any(item.cycles_on_site is not None for item in existing):
                        row.cycles_on_site = sum((
                            item.cycles if item.cycles_on_site is None else item.cycles_on_site
                            for item in existing
                        ), Decimal(0))
                    for duplicate in existing[1:]:
                        had_credits = duplicate.cycles != 0 or duplicate.cycles_on_site not in (None, Decimal(0))
                        duplicate.cycles = Decimal(0)
                        if duplicate.cycles_on_site is not None:
                            duplicate.cycles_on_site = Decimal(0)
                        duplicate.instruction_type = key[2]
                        duplicate.source_snapshot = latest
                        if had_credits:
                            duplicate.source_warning = _("Split billing entry consolidated into record #{}; this record and its comment were retained.").format(row.pk)
                        duplicate.save()
                if row.cycles_on_site is not None and row.cycles_on_site > amount:
                    row.source_warning = _("Studis reduced cycles from {} to {}; on-site preference {} was capped.").format(
                        row.cycles, amount, row.cycles_on_site,
                    )
                    row.cycles_on_site = amount
                row.cycles = amount
                row.instruction_type = key[2]
                row.source_snapshot = latest
                row.save()
            snapshots.append(latest)
    return snapshots
