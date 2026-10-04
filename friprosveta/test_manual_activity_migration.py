from importlib import import_module
from unittest import skipUnless

from django.db import IntegrityError, ProgrammingError, connection, models, transaction
from django.test import TransactionTestCase
from django.test.utils import isolate_apps


@skipUnless(connection.vendor == "postgresql", "PostgreSQL schema compatibility")
class ManualActivityMigrationSchemaTest(TransactionTestCase):
    def setUp(self):
        isolated_apps = isolate_apps("friprosveta")
        isolated_apps.enable()
        self.addCleanup(isolated_apps.disable)

        class Activity(models.Model):
            activity_ptr = models.IntegerField(
                primary_key=True, db_column="activity_ptr_id"
            )

            class Meta:
                app_label = "friprosveta"
                db_table = "test_manual_migration_activity"

        class ManualActivity(models.Model):
            activity = models.OneToOneField(Activity, null=True, on_delete=models.SET_NULL)

            class Meta:
                app_label = "friprosveta"
                db_table = "test_manual_migration_manualactivity"

        self.activity = Activity
        self.manual_activity = ManualActivity
        self.migration = import_module(
            "friprosveta.migrations.0016_manualactivity_activity"
        )
        self.addCleanup(self.drop_tables)
        with connection.cursor() as cursor:
            cursor.execute(
                'CREATE TEMP TABLE test_manual_migration_manualactivity '
                '(id integer PRIMARY KEY)'
            )

    def drop_tables(self):
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS test_manual_migration_manualactivity')
            cursor.execute('DROP TABLE IF EXISTS test_manual_migration_activity')

    def create_activity_table(self, parent_definition):
        with connection.cursor() as cursor:
            cursor.execute(
                'CREATE TEMP TABLE test_manual_migration_activity '
                '(id integer PRIMARY KEY, activity_ptr_id integer {})'.format(
                    parent_definition
                )
            )
            cursor.execute(
                'INSERT INTO test_manual_migration_activity VALUES (1, 101)'
            )

    def repair_and_add_field(self):
        with connection.schema_editor() as schema_editor:
            self.migration.ensure_activity_parent_unique(
                self.activity._meta.apps, schema_editor
            )
            schema_editor.add_field(
                self.manual_activity, self.manual_activity._meta.get_field("activity")
            )

    def constraints(self):
        with connection.cursor() as cursor:
            return connection.introspection.get_constraints(
                cursor, self.activity._meta.db_table
            )

    def test_separate_primary_key_gets_unique_parent_link_and_working_foreign_key(self):
        self.create_activity_table("NOT NULL")

        # Reproduce the deployment failure before repairing the parent link.
        with self.assertRaises(ProgrammingError):
            with connection.schema_editor() as schema_editor:
                schema_editor.add_field(
                    self.manual_activity,
                    self.manual_activity._meta.get_field("activity"),
                )

        self.repair_and_add_field()

        constraints = self.constraints()
        self.assertTrue(
            constraints["friprosveta_activity_activity_ptr_id_unique"]["unique"]
        )
        self.assertTrue(
            any(
                c["primary_key"] and c["columns"] == ["id"]
                for c in constraints.values()
            )
        )
        with connection.cursor() as cursor:
            cursor.execute(
                'INSERT INTO test_manual_migration_manualactivity VALUES (1, 101)'
            )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        'INSERT INTO test_manual_migration_manualactivity VALUES (2, 999)'
                    )

        # A retry must not add a second constraint.
        with connection.schema_editor() as schema_editor:
            self.migration.ensure_activity_parent_unique(
                self.activity._meta.apps, schema_editor
            )
        self.assertEqual(self.constraints(), constraints)

    def test_existing_unique_parent_link_is_preserved(self):
        self.create_activity_table("NOT NULL UNIQUE")
        before = self.constraints()

        self.repair_and_add_field()

        self.assertEqual(self.constraints(), before)

    def test_fresh_schema_primary_key_is_preserved(self):
        with connection.cursor() as cursor:
            cursor.execute(
                'CREATE TEMP TABLE test_manual_migration_activity '
                '(activity_ptr_id integer PRIMARY KEY)'
            )
        before = self.constraints()

        self.repair_and_add_field()

        self.assertEqual(self.constraints(), before)

    def test_duplicate_parent_links_fail_without_changing_rows_or_schema(self):
        self.create_activity_table("NOT NULL")
        with connection.cursor() as cursor:
            cursor.execute(
                'INSERT INTO test_manual_migration_activity VALUES (2, 101)'
            )
        before = self.constraints()

        with self.assertRaises(IntegrityError):
            self.repair_and_add_field()

        self.assertEqual(self.constraints(), before)
        with connection.cursor() as cursor:
            cursor.execute('SELECT COUNT(*) FROM test_manual_migration_activity')
            self.assertEqual(cursor.fetchone()[0], 2)
            columns = connection.introspection.get_table_description(
                cursor, self.manual_activity._meta.db_table
            )
        self.assertNotIn("activity_id", [column.name for column in columns])
