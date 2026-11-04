from datetime import date, datetime

from django.test import TestCase
from django.urls import reverse

from timetable.models import ActivitySet, ClassroomSet, Group, GroupSet, Timetable


class HomepageGroupProgrammeTests(TestCase):
    def setUp(self):
        self.groupset = GroupSet.objects.create(name="Groups", slug="homepage-groups", created=datetime.now())
        activityset = ActivitySet.objects.create(name="Activities", slug="homepage-activities")
        classrooms = ClassroomSet.objects.create(name="Rooms", slug="homepage-rooms", created=date.today())
        self.timetable = Timetable.objects.create(
            name="Winter", slug="homepage-test", public=True,
            groupset=self.groupset, activityset=activityset, classroomset=classrooms,
        )

    def group(self, short_name, name, *, visible=True, groupset=None):
        return Group.objects.create(
            groupset=groupset or self.groupset, short_name=short_name,
            name=name, size=20, visible_in_navigation=visible,
        )

    def test_groups_are_listed_under_programmes_without_changing_group_links(self):
        second_year = self.group("2_BUN-RI", "2. letnik, Računalništvo in informatika, prva stopnja: univerzitetni")
        first_year = self.group("1_BUN-RI", "1. letnik, Računalništvo in informatika, prva stopnja: univerzitetni")
        professional = self.group("1_BVS-RI", "1. letnik, Računalništvo in informatika, prva stopnja: visokošolski strokovni")
        isrm = self.group("1_BUN-RM", "1. letnik, Računalništvo in matematika, prva stopnja: univerzitetni")
        masters = self.group("1_BMA-MM", "1. letnik, Multimedija, druga stopnja: magistrski")
        custom = self.group("CUSTOM", "Special study group")
        hidden = self.group("1_BUN-UI", "Hidden group", visible=False)
        other_groupset = GroupSet.objects.create(name="Other", slug="other-homepage-groups", created=datetime.now())
        foreign = self.group("1_BUN-RI", "Another timetable's group", groupset=other_groupset)

        response = self.client.get(reverse("results", kwargs={"timetable_slug": self.timetable.slug}))

        self.assertEqual(response.status_code, 200)
        programmes = response.context["studyGroupProgrammes"]
        self.assertEqual([(item["code"], item["label"]) for item in programmes[:3]], [
            ("BUN-RI", "Univerzitetni študij"),
            ("BVS-RI", "Visokošolski študij"),
            ("BUN-RM", "IŠRM"),
        ])
        self.assertEqual(programmes[0]["groups"], [first_year, second_year])
        self.assertEqual(programmes[1]["groups"], [professional])
        self.assertEqual(programmes[2]["groups"], [isrm])
        self.assertEqual(next(item["label"] for item in programmes if item["code"] == "BMA-MM"),
                         "Multimedija, druga stopnja: magistrski")
        self.assertEqual(next(item["groups"] for item in programmes if item["code"] == "OTHER"), [custom])
        for group in (first_year, second_year, professional, isrm, masters, custom):
            self.assertContains(response, "?group={}".format(group.pk))
        self.assertNotContains(response, "?group={}".format(hidden.pk))
        self.assertNotContains(response, "?group={}".format(foreign.pk))

    def test_groups_from_same_programme_remain_together_when_years_have_other_groups(self):
        third = self.group("3_BUN-RI", "3. letnik, Računalništvo in informatika, prva stopnja: univerzitetni")
        first = self.group("1_BUN-RI", "1. letnik, Računalništvo in informatika, prva stopnja: univerzitetni")
        self.group("2_BVS-RI", "2. letnik, Računalništvo in informatika, prva stopnja: visokošolski strokovni")

        response = self.client.get(reverse("results", kwargs={"timetable_slug": self.timetable.slug}))
        university = next(item for item in response.context["studyGroupProgrammes"] if item["code"] == "BUN-RI")
        self.assertEqual(university["groups"], [first, third])
