from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from friprosveta.models import Student, StudentEnrollment, StudentNumberAlias, Study, Subject, Timetable
from friprosveta.studis import Najave, Sifranti, Studenti, Studij
from timetable.models import ActivityRealization


def get_parents(studijsko_drevo, entry_id, type_=5):
    """
    The method get on dict class is used for a reason:
    if the given key does not exist, it returns None
    instead of raising an Exception.
    """
    entries = dict()
    entry = studijsko_drevo.get((entry_id, type_))
    while entry:
        entries[entry["type"]] = entry
        type_ -= 1
        entry = studijsko_drevo.get((entry.get("parent"), type_))
    return entries


def get_study_classyear(studijsko_drevo, entry_id):
    if (entry_id, 5) not in studijsko_drevo:
        print("Entry not in studijsko drevo, returning PAD")
        return "PAD", 8
    study_mapper = {"Upravna informatika": "BUN-UI", "Izmenjave": "IZMENJAVE"}
    classyear_mapper = {"B": 8, "D": 4}
    entries = get_parents(studijsko_drevo, entry_id)
    classyear = int(
        classyear_mapper.get(entries[5]["short_title"], entries[5]["short_title"])
    )

    entry2_short = study_mapper.get(
        entries[2]["short_title"].strip(), entries[2]["short_title"].strip()
    )
    try:
        print("Constructing study")
        study = "{}-{}".format(entries[1]["short_title"].strip(), entry2_short)
        print(f"Got {study}.")
        # Če imamo podatek dodaj smer
        if entries[3]["short_title"] is not None:
            study += f"-{entries[3]['short_title']}"
            print(f"Adding 'smer': {study}.")

    except Exception:
        study = "{}".format(entry2_short)
        print(f"Got exception, setting study to {study}.")

    study = study_mapper.get(study, study)
    print(f"Returning {study}, {classyear}")
    return (study, classyear)


class Command(BaseCommand):
    """
    Get StudentEnrollments from Studis
    """

    args = "import_studis_students timetable_slug year date"
    help = """Enroll students to subjects from studis using
enrollment data on the given date.
Date must be in format YYYY-MM-DD.
Year is the first part in current studijsko leto 2014/2015 -> 2014."""

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug", nargs=1, type=str)
        parser.add_argument("year", nargs=1, type=str)
        parser.add_argument("date", nargs=1, type=str)
        # Unconfirmed enrollments
        parser.add_argument(
            "--unconfirmed",
            action="store_true",
            dest="unconfirmed",
            help="Process unconfirmed enrollments",
        )
        # Unfinished enrollments
        parser.add_argument(
            "--unfinished",
            action="store_true",
            dest="unfinished",
            help="Process unfinished enrollments",
        )
        # Unconfirmed enrollments
        parser.add_argument(
            "--preenrolment",
            action="store_true",
            dest="preenrolment",
            help="Process preenrollments",
        )

    def handle(self, *args, **options):
        timetable = Timetable.objects.get(slug=options["timetable_slug"][0])
        year = options["year"][0]
        date = options["date"][0]
        self.year = year
        self.stdout.write("Loading data")
        sifranti = Sifranti()
        studij = Studij(year)
        self.studij = studij
        self.najave = Najave(year)
        studenti = Studenti()

        studijsko_drevo = studij.get_studijsko_drevo()
        self.students = studenti.get_student_enrollments(
            date,
            unfinished=options["unfinished"],
            unconfirmed=options["unconfirmed"],
            preenrolment=options["preenrolment"],
        )

        if not isinstance(self.students, list) or not self.students:
            raise ValueError('Studis returned no student enrollments; existing local enrollments were kept.')
        self.stdout.write("got {} student enrollments".format(len(self.students)))

        self.enrollment_types = sifranti.get_tipi_vpisa()
        self.izredni_studij_id = sifranti.get_nacini_studija_izredni_studij_id
        subjects = studij.get_predmeti()
        self.stdout.write("got {} subjects".format(len(subjects)))
        self.studis_activities = studij.get_izvajanja()
        self.stdout.write("Data loaded")
        self.subjects = {subject["id"]: subject for subject in subjects}
        self.studijsko_drevo = {(e["id"], e["type"]): e for e in studijsko_drevo}
        # self.stderr.write("{}".format(self.studijsko_drevo))
        self.padstudy = Study.objects.get(short_name="PAD")
        self.enrol_students(timetable)
        # regular_studies_subjects = self.getRegularSubjects(timetable)
        # Commented out by Gregor, not needed on UniTime
        # crossections.fixRegularSubjectsEnrollments(
        #     timetable, regular_studies_subjects, padstudy
        # )

    @staticmethod
    def _remember_number(student, number):
        alias, _created = StudentNumberAlias.objects.get_or_create(number=number, defaults={"student": student})
        if alias.student_id != student.pk:
            raise CommandError("Student number {} has conflicting identities; reconcile them before importing.".format(number))

    def _merge_student(self, student, duplicate):
        """Retain attendance and history when Studis identifies duplicate records."""
        student_follows = set(student.follows.values_list("pk", flat=True))
        duplicate_follows = set(duplicate.follows.values_list("pk", flat=True))
        if student_follows or duplicate_follows:
            # Explicit follows suppress all group-derived attendance. Snapshot
            # each record's effective attendance before combining their groups.
            if not student_follows:
                student_follows.update(ActivityRealization.objects.filter(groups__students=student)
                                       .values_list("pk", flat=True))
            if not duplicate_follows:
                duplicate_follows.update(ActivityRealization.objects.filter(groups__students=duplicate)
                                         .values_list("pk", flat=True))
            student.follows.add(*(student_follows | duplicate_follows))
        student.groups.add(*duplicate.groups.values_list("pk", flat=True))
        duplicate.enrolled_subjects.update(student=student)
        duplicate.initiated_exchanges.update(initiator_student=student)
        duplicate.requested_exchange_finalizations.update(requested_finalizer_student=student)
        duplicate.number_aliases.update(student=student)
        self._remember_number(student, duplicate.studentId)
        duplicate.delete()

    def _resolve_student(self, entry):
        """Match UPN first, allowing Studis to correct a number's stored UPN."""
        number = entry["vpisna_stevilka"].strip()
        upn = (entry.get("upn") or "").strip().lower()
        aliases = StudentNumberAlias.objects.filter(number=number).values("student_id")
        query = Q(studentId=number) | Q(pk__in=aliases)
        if upn:
            query |= Q(upn__iexact=upn)
        matches = list(Student.objects.select_for_update().filter(query).order_by("pk"))
        numbered = next((s for s in matches if s.studentId == number), None)
        known_upns = {(s.upn or "").strip().lower() for s in matches} - {""}
        if not upn and len(known_upns) > 1:
            raise CommandError(
                "Student number {} has conflicting identities (UPNs: {}). "
                "Reconcile them before importing.".format(number, ", ".join(sorted(known_upns)))
            )
        identified = [s for s in matches if (s.upn or "").strip().lower() in ({upn} if upn else known_upns)]
        aliased_ids = set(aliases.values_list("student_id", flat=True))
        aliased = next((s for s in matches if s.pk in aliased_ids), None)
        student = identified[0] if identified else (aliased or numbered)
        if student is None:
            student = Student.objects.create(
                studentId=number, upn=upn or None, name=entry["ime"], surname=entry["priimek"],
            )
            self._remember_number(student, number)
            return student
        # The incoming Studis UPN takes precedence over a stored UPN on the
        # number or its alias. Keep the incoming UPN owner's primary key when
        # one exists; otherwise correct the numbered record in place.
        for duplicate in matches:
            if duplicate.pk != student.pk:
                duplicate_number = duplicate.studentId
                self._merge_student(student, duplicate)
                self.stdout.write("Merged student number {} into UPN {}.".format(duplicate_number, upn))
        previous_number = student.studentId
        previous_upn = student.upn
        self._remember_number(student, previous_number)
        self._remember_number(student, number)
        values = {"name": entry["ime"], "surname": entry["priimek"]}
        if upn:
            # A UPN-less historical alias can contribute enrollments without
            # replacing the current number last supplied with this identity.
            values["studentId"] = number
            values["upn"] = upn
        changed = [field for field, value in values.items() if getattr(student, field) != value]
        for field in changed:
            setattr(student, field, values[field])
        if changed:
            student.save(update_fields=changed)
        if student.studentId != previous_number:
            self.stdout.write("Updated student number {} -> {} for UPN {}.".format(previous_number, number, upn))
        if previous_upn and student.upn != previous_upn:
            self.stdout.write("Updated UPN {} -> {} for student number {} from Studis.".format(
                previous_upn, student.upn, number,
            ))
        return student

    @transaction.atomic
    def enrol_students(
        self, current_timetable, enrollment_types=[1, 4, 26, 41, 42, 43, 47]
    ):
        """
        Enroll students to subjects for current timetable.
        """
        regular_enrollments = [4, 26]
        # Later Studis sources still replace earlier versions of the same
        # enrollment number. Different numbers with one UPN contribute to the
        # same person's enrollments instead of erasing each other's courses.
        latest = {}
        for index, entry in enumerate(self.students):
            number = entry["vpisna_stevilka"].strip()
            previous = latest.get(number)
            upn = (entry.get("upn") or "").strip().lower()
            previous_upn = previous[1]["upn"] if previous else ""
            # Studis source precedence applies to UPN corrections too. A
            # missing value retains the most recent non-empty source value.
            latest[number] = (index, {**entry, "upn": upn or previous_upn})
        students = [entry for _index, entry in sorted(latest.values(), key=lambda item: item[0])]

        groupset = current_timetable.groupset
        StudentEnrollment.objects.filter(groupset=groupset).delete()
        # Complete every identity merge before writing this import's enrollments.
        # A later row may merge records resolved earlier, so use their final
        # alias owners rather than retaining potentially deleted student objects.
        for student in students:
            self._resolve_student(student)
        student_pks = dict(StudentNumberAlias.objects.filter(number__in=latest)
                           .values_list("number", "student_id"))

        subjects_not_found = []
        fallback_study = Study.objects.get(short_name="PAD")
        for student in students:
            # json.dump(student, self.stderr)
            study_short_name, classyear = get_study_classyear(
                self.studijsko_drevo, student["id_izvajanje_studija"]
            )
            izredni = student["id_nacin_studija"] == self.izredni_studij_id
            try:
                study = Study.objects.get(short_name=study_short_name)
            except:
                self.stderr.write(
                    "student {} - study {} not found:".format(
                        student["vpisna_stevilka"], study_short_name
                    )
                )
                study = fallback_study

            studis_enrollment_type_id = student["id_tip_vpisa"]
            student_id = student["vpisna_stevilka"].strip()
            source = student.get("source", None)
            database_student_id = student_pks[student_id]
            subjects_to_enroll = []
            for entry in student["predmetnik"]:
                if (not entry["opravlja_vaje"]) and (not entry["opravlja_predavanja"]):
                    if (
                        entry["opravlja_vaje"] is not None
                        and entry["opravlja_predavanja"] is not None
                    ):
                        continue
                studis_subject = self.subjects.get(entry["id_predmet"], None)
                if studis_subject is None:
                    self.stdout.write(
                        "Skiping subject with id {0}".format(entry["id_predmet"])
                    )
                    continue
                assert studis_subject["sifra"] == entry["sifra_predmeta"]

                subject = Subject.objects.filter(code=studis_subject["sifra"])
                assert (
                    len(subject) <= 1
                ), "More than one subject\
with code {0} in database.".format(
                    subject.code
                )
                if len(subject) == 0:
                    self.stderr.write(
                        "Student {} - missing subject {}".format(
                            student_id, studis_subject["sifra"]
                        )
                    )
                    if subject not in subjects_not_found:
                        subjects_not_found.append(subject)
                    continue
                subject = subject[0]
                subjects_to_enroll.append(subject)
                # subjects = currentTimetable.subjects.filter(code=subject.code)
                # if subjects.count() == 0:
                #    self.stdout.write("Subject with code {0} missing from the current timetable".format(subject))
                #    continue
            for subject in subjects_to_enroll:
                enrollment_study = study
                enrollment_classyear = int(classyear)
                studis_studies = subject.get_studis_studies(
                    self.year, self.najave, self.studij
                )
                student_study = (enrollment_classyear, study.short_name)
                if (
                    student_study not in studis_studies
                    or studis_enrollment_type_id not in regular_enrollments
                ):
                    enrollment_study = self.padstudy
                    enrollment_classyear = 8

                StudentEnrollment.objects.update_or_create(
                    groupset=groupset,
                    student_id=database_student_id,
                    subject=subject,
                    defaults={"source": source, "enrollment_type": studis_enrollment_type_id,
                              "study": enrollment_study, "classyear": enrollment_classyear,
                              "regular_enrollment": not izredni},
                )
