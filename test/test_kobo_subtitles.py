"""Run with python -m unittest discover -s test -p 'test_kobo_subtitles.py'."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
from shutil import copyfile
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from lxml import html

from cps import app, cli_param, config, config_sql, ub, updater_thread, web_server
from cps.main import main


class KoboSubtitleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        library = root / "metadata.db"
        copyfile(Path(__file__).resolve().parents[1] / "library" / "metadata.db", library)
        with closing(sqlite3.connect(library)) as db, db:
            db.create_function("title_sort", 1, str)
            db.create_function("uuid4", 0, lambda: str(uuid4()))
            for book_id in (1, 2, 3):
                db.execute("INSERT INTO books (id, title, path) VALUES (?, ?, ?)", (book_id, str(book_id), str(book_id)))
                db.execute("INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, 'EPUB', 10, 'book')",
                           (book_id,))
            db.executemany(
                "INSERT INTO custom_columns (id, label, name, datatype, normalized, is_multiple, mark_for_delete) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (101, "subtitle", "Subtitle", "text", 1, 0, 0),
                    (102, "pages", "Pages", "int", 0, 0, 0),
                    (103, "computed", "Computed", "composite", 0, 0, 0),
                    (104, "topics", "Topics", "text", 1, 1, 0),
                    (105, "old_subtitle", "Old subtitle", "text", 1, 0, 1),
                ],
            )
            db.executescript("""
                CREATE TABLE custom_column_101 (id INTEGER PRIMARY KEY, value TEXT);
                CREATE TABLE books_custom_column_101_link (book INTEGER, value INTEGER);
                CREATE TABLE custom_column_102 (id INTEGER PRIMARY KEY, book INTEGER, value INTEGER);
                INSERT INTO custom_column_101 VALUES (1, '  A tale of two cities  '), (2, '   ');
                INSERT INTO books_custom_column_101_link VALUES (1, 1), (2, 2);
                INSERT INTO custom_column_102 VALUES (1, 1, 0);
            """)
            cls.book_uuids = dict(db.execute("SELECT id, uuid FROM books"))

        settings = str(root / "app.db")
        ub.init_db(settings)
        key, _ = config_sql.get_encryption_key(str(root))
        config_sql.load_configuration(ub.session, key)
        with ub.session.bind.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE settings SET config_calibre_dir=?, config_kobo_sync=1, config_kepubifypath=''", (str(root),)
            )
        # Exercise migration of an existing settings table without the new column.
        with closing(sqlite3.connect(settings)) as db, db:
            db.execute("ALTER TABLE settings DROP COLUMN config_kobo_subtitle_column")
        user = ub.session.query(ub.User).filter_by(name="admin").one()
        token = ub.RemoteAuthToken()
        token.user_id, token.token_type, token.expiration = user.id, 1, datetime.max
        ub.session.add(token)
        ub.session.commit()
        cls.url = f"/kobo/{token.auth_token}"

        gdrive = str(root / "gdrive.db")
        with patch.object(cli_param, "gd_path", gdrive), \
                patch.object(sys, "argv", ["cps.py", "-p", settings, "-g", gdrive, "-o", str(root / "test.log")]), \
                patch.object(updater_thread, "start"), patch.object(web_server, "start", return_value=True), \
                patch("cps.schedule.register_scheduled_tasks"), patch("cps.schedule.register_startup_tasks"):
            try:
                main()
            except SystemExit as error:
                if error.code != 0:
                    raise

    def setUp(self):
        self.client = app.test_client()

    def metadata(self, book_id):
        response = self.client.get(f"{self.url}/v1/library/{self.book_uuids[book_id]}/metadata")
        self.assertEqual(response.status_code, 200)
        return response.get_json()[0]

    def test_default_is_used_for_sync_and_metadata(self):
        self.assertEqual(config.config_kobo_subtitle_column, "#subtitle")
        metadata = self.metadata(1)
        self.assertEqual(metadata["Title"], "1")
        self.assertEqual(metadata["Subtitle"], "A tale of two cities")
        self.assertNotIn("Subtitle", self.metadata(2))
        self.assertNotIn("Subtitle", self.metadata(3))

        response = self.client.get(f"{self.url}/v1/library/sync")
        self.assertEqual(response.status_code, 200)
        books = [item["NewEntitlement"]["BookMetadata"] for item in response.get_json() if "NewEntitlement" in item]
        self.assertEqual({book["Title"]: book.get("Subtitle") for book in books},
                         {"1": "A tale of two cities", "2": None, "3": None})

    def test_disabled_missing_and_unsupported_columns_are_omitted(self):
        for column in ("", "#no_such_column", "#computed", "#topics", "#old_subtitle"):
            with self.subTest(column=column), patch.object(config, "config_kobo_subtitle_column", column):
                self.assertNotIn("Subtitle", self.metadata(1))

    def test_admin_can_choose_a_numeric_column_or_disable_subtitles(self):
        self.metadata(1)
        page = self.client.get("/admin/config")
        self.assertEqual(page.status_code, 200)
        key = "config_kobo_subtitle_column"
        form, = html.fromstring(page.data).xpath(f'//input[@id="{key}"]/ancestor::form')
        original = dict(form.form_values())
        self.assertEqual(original[key], "#subtitle")
        try:
            for value in ("pages", "#pages"):
                response = self.client.post("/admin/ajaxconfig", data={**original, key: value})
                self.assertEqual(response.get_json()["result"][0]["type"], "success")
                self.assertEqual(self.metadata(1)["Subtitle"], "0")
                self.assertNotIn("Subtitle", self.metadata(2))
            response = self.client.post("/admin/ajaxconfig", data={**original, key: ""})
            self.assertEqual(response.get_json()["result"][0]["type"], "success")
            self.assertNotIn("Subtitle", self.metadata(1))
        finally:
            response = self.client.post("/admin/ajaxconfig", data=original)
            self.assertEqual(response.get_json()["result"][0]["type"], "success")
