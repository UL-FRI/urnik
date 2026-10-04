import logging

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from friprosveta.models import Subject
from friprosveta.studis import Najave
from timetable.models import TimetableSet
from friprosveta.services.cycle_source import refresh_cycle_source

logger = logging.getLogger(__name__)

class Command(BaseCommand):
    """
    Get najave from studis.
    """

    args = "import_studis_najave timetable_slug year semester_id"
    help = """Usage:
import_studis_najave timetable_slug year semester_id

Year is the first part in the study year:
2015/2016 -> 2015

Semester can be 1 (zimski), 2(poletni), 3(celoletni) or 4(blocni).
"""

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug", nargs=1, type=str)
        parser.add_argument("year", nargs=1, type=str)
        parser.add_argument("semester_id", nargs=1, type=str)

        parser.add_argument(
            "--subject",
            nargs=1,
            action="store",
            dest="subject",
            help="Only update subject with the given code.",
        ),

    def handle(self, *args, **options):
        logger.info("Entering handle")
        logger.debug("Args: {}".format(args))
        logger.debug("Options: {}".format(options))
        timetable_set = TimetableSet.objects.get(slug=options["timetable_slug"][0])
        year = options["year"][0]
        semester_id = options["semester_id"][0]

        subject_codes = set()
        if options["subject"] is not None:
            subject_codes.add(options["subject"][0])
        else:
            # for timetable in timetable_set.timetables.all():
            #    timetable = Timetable.objects.get(id=timetable.id)
            #    subjects = timetable.subjects
            #    subject_codes.update(subject.code for subject in subjects)
            subject_codes.update(subject.code for subject in Subject.objects.all())

        try:
            snapshots = refresh_cycle_source(
                timetable_set, int(year), int(semester_id),
                subject_codes=subject_codes if options["subject"] is not None else None,
                client=Najave(year, cached=False),
            )
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write("Incrementally refreshed {} course(s) for {}/semester {}.".format(
            len(snapshots), year, semester_id,
        ))
