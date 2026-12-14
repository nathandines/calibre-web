"""Run with python -m unittest discover -s test -p 'test_tag_shelves.py'."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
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
from cps.services.SyncToken import SyncToken


class TagShelfTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        cls.library = root / "metadata.db"
        cls.original = root / "original.db"
        copyfile(Path(__file__).resolve().parents[1] / "library" / "metadata.db", cls.original)
        with closing(sqlite3.connect(cls.original)) as db, db:
            db.create_function("title_sort", 1, str)
            db.create_function("uuid4", 0, lambda: str(uuid4()))
            for book_id in (1, 2, 3):
                db.execute("INSERT INTO books (id, title, path) VALUES (?, ?, ?)", (book_id, str(book_id), str(book_id)))
                db.execute("INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, 'EPUB', 10, 'book')",
                           (book_id,))
            db.executemany("INSERT INTO tags (id, name) VALUES (?, ?)", [(1, "Fiction"), (2, "History"), (3, "Hidden")])
            db.executemany("INSERT INTO books_tags_link (book, tag) VALUES (?, ?)", [(1, 1), (2, 1), (1, 2), (2, 3)])
        copyfile(cls.original, cls.library)
        settings = str(root / "app.db")
        ub.init_db(settings)
        key, _ = config_sql.get_encryption_key(str(root))
        config_sql.load_configuration(ub.session, key)
        with ub.session.bind.begin() as connection:
            connection.exec_driver_sql("UPDATE settings SET config_calibre_dir=?, config_kobo_sync=0", (str(root),))
        admin = ub.session.query(ub.User).filter_by(name="admin").one()
        restricted = ub.User(name="restricted", denied_tags="Hidden")
        ub.session.add(restricted)
        ub.session.commit()
        cls.admin_id, cls.restricted_id = admin.id, restricted.id

        gdrive = str(root / "gdrive.db")
        with patch.object(cli_param, "gd_path", gdrive), \
                patch.object(sys, "argv", ["cps.py", "-p", settings, "-g", gdrive, "-r", "-o", str(root / "test.log")]), \
                patch.object(updater_thread, "start"), patch.object(web_server, "start", return_value=True), \
                patch("cps.schedule.register_scheduled_tasks"), patch("cps.schedule.register_startup_tasks"):
            try:
                main()
            except SystemExit as error:
                if error.code != 0:
                    raise

    def setUp(self):
        replacement = self.library.with_suffix(".replacement")
        copyfile(self.original, replacement)
        replacement.replace(self.library)
        ub.session.query(ub.BookShelf).delete()
        ub.session.query(ub.Shelf).delete()
        ub.session.query(ub.ShelfArchive).delete()
        ub.session.query(ub.ArchivedBook).delete()
        ub.session.query(ub.User).update({ub.User.mirror_calibre_tags: False, ub.User.kobo_export_tag_shelves: False})
        ub.session.commit()

    def enable(self, *users):
        ub.session.query(ub.User).filter(ub.User.id.in_(users)).update({ub.User.mirror_calibre_tags: True})
        ub.session.commit()

    def refresh(self):
        from cps.tasks.tag_shelves import refresh_tag_shelves

        with app.app_context():
            refresh_tag_shelves()
        ub.session.expire_all()

    def shelves(self, user_id):
        return {shelf.name: {book.book_id for book in shelf.books}
                for shelf in ub.session.query(ub.Shelf).filter_by(user_id=user_id)}

    def test_opt_in_and_visibility_with_kobo_disabled(self):
        self.assertFalse(config.config_kobo_sync)
        self.refresh()
        self.assertEqual(self.shelves(self.admin_id), {})
        self.enable(self.admin_id, self.restricted_id)
        before = self.library.read_bytes()
        self.refresh()
        self.assertEqual(self.shelves(self.admin_id), {"Fiction": {1, 2}, "History": {1}, "Hidden": {2}})
        self.assertEqual(self.shelves(self.restricted_id), {"Fiction": {1}, "History": {1}})

        ub.session.add(ub.ArchivedBook(user_id=self.admin_id, book_id=2, is_archived=True))
        ub.session.commit()
        self.refresh()
        self.assertEqual(self.shelves(self.admin_id), {"Fiction": {1}, "History": {1}})
        self.assertEqual(self.library.read_bytes(), before)
        self.assertFalse(ub.session.query(ub.Shelf).filter_by(kobo_sync=True).count())

    def test_replaced_database_updates_managed_shelves_without_touching_manual_shelves(self):
        manual = ub.Shelf(user_id=self.admin_id, name="Fiction")
        ub.session.add(manual)
        manual.books.append(ub.BookShelf(book_id=3))
        ub.session.commit()
        self.enable(self.admin_id)
        self.refresh()
        self.assertEqual(self.shelves(self.admin_id)["Fiction (tag)"], {1, 2})
        generated = ub.session.query(ub.Shelf).filter_by(user_id=self.admin_id, calibre_tag_id=1).one()
        identifier, modified = generated.uuid, generated.last_modified
        self.refresh()
        self.assertEqual(generated.last_modified, modified)

        replacement = self.library.with_suffix(".replacement")
        copyfile(self.library, replacement)
        with closing(sqlite3.connect(replacement)) as db, db:
            db.execute("UPDATE tags SET name='Speculative Fiction' WHERE id=1")
            db.execute("DELETE FROM books_tags_link WHERE tag=1 AND book=1")
            db.execute("DELETE FROM books_tags_link WHERE tag=2")
            db.execute("INSERT INTO books_tags_link (book, tag) VALUES (3, 1)")
        replacement.replace(self.library)

        self.refresh()
        self.assertEqual(self.shelves(self.admin_id),
                         {"Fiction": {3}, "Speculative Fiction": {2, 3}, "Hidden": {2}})
        self.assertEqual(generated.uuid, identifier)
        self.assertGreater(generated.last_modified, modified)

        ub.session.query(ub.User).filter_by(id=self.admin_id).one().mirror_calibre_tags = False
        ub.session.commit()
        copyfile(self.original, self.library)
        self.refresh()
        self.assertEqual(generated.name, "Speculative Fiction")

    def test_missing_library_preserves_existing_shelves(self):
        self.enable(self.admin_id)
        self.refresh()
        before = self.shelves(self.admin_id)
        moved = self.library.with_suffix(".missing")
        self.library.rename(moved)
        try:
            with self.assertRaises(RuntimeError):
                self.refresh()
            self.assertEqual(self.shelves(self.admin_id), before)
        finally:
            moved.rename(self.library)
            self.refresh()

    def test_profile_can_enable_and_refresh_without_kobo(self):
        client = app.test_client()
        login, = html.fromstring(client.get("/login").data).xpath('//form[.//input[@name="username"]]')
        fields = dict(login.form_values())
        fields.update(username="admin", password="admin123", submit="")
        self.assertEqual(client.post("/login", data=fields).status_code, 302)

        profile, = html.fromstring(client.get("/me").data).xpath('//input[@name="mirror_calibre_tags"]/ancestor::form')
        form = dict(profile.form_values())
        form["mirror_calibre_tags"] = "on"
        with patch("cps.web.queue_tag_shelf_refresh") as queued:
            self.assertEqual(client.post("/me", data=form).status_code, 200)
            queued.assert_called_once()
        self.refresh()
        shelf_id = ub.session.query(ub.Shelf.id).filter_by(user_id=self.admin_id, calibre_tag_id=1).scalar()
        page = client.get(f"/shelf/{shelf_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Managed by a Calibre tag", page.data)
        csrf = {"csrf_token": form["csrf_token"]}
        with patch("cps.shelf.queue_tag_shelf_refresh") as queued:
            self.assertEqual(client.post("/shelf/refresh-tags", data=csrf).status_code, 302)
            queued.assert_called_once()
        self.assertEqual(client.post(f"/shelf/add/{shelf_id}/3", data=csrf,
                                     headers={"X-Requested-With": "XMLHttpRequest"}).status_code, 403)

    def test_explicit_reconnect_queues_refresh_without_kobo(self):
        with patch("cps.admin.queue_tag_shelf_refresh") as queued:
            self.assertEqual(app.test_client().get("/reconnect").status_code, 200)
            queued.assert_called_once_with(from_public_reconnect=True)

    def test_kobo_collection_export_is_separate(self):
        from cps.kobo import sync_shelves
        from cps.shelf import set_tag_shelf_kobo_sync

        self.enable(self.admin_id)
        self.refresh()
        shelf = ub.session.query(ub.Shelf).filter_by(user_id=self.admin_id, calibre_tag_id=1).one()
        user = ub.session.get(ub.User, self.admin_id)
        cursor = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        with app.test_request_context(), patch("cps.kobo.current_user", user), patch("cps.shelf.current_user", user), \
                patch("cps.db.current_user", user):
            for selected_only in (False, True):
                result = []
                sync_shelves(SyncToken(), result, selected_only)
                self.assertEqual(result, [])

            set_tag_shelf_kobo_sync(shelf, True)
            result = []
            sync_shelves(SyncToken(tags_last_modified=cursor), result)
            self.assertEqual(result[0]["NewTag"]["Tag"]["Id"], shelf.uuid)
            self.assertEqual(len(result[0]["NewTag"]["Tag"]["Items"]), 2)
            sync_token = SyncToken()
            sync_shelves(sync_token, [])
            with closing(sqlite3.connect(self.library)) as library, library:
                library.execute("DELETE FROM books_tags_link WHERE book=2 AND tag=1")
            self.refresh()
            result = []
            sync_shelves(sync_token, result)
            self.assertEqual(result[0]["ChangedTag"]["Tag"]["Id"], shelf.uuid)
            self.assertEqual(len(result[0]["ChangedTag"]["Tag"]["Items"]), 1)
            set_tag_shelf_kobo_sync(shelf, False)
            result = []
            sync_shelves(SyncToken(tags_last_modified=cursor), result)
            self.assertEqual(result[0]["DeletedTag"]["Tag"]["Id"], shelf.uuid)

    def test_bulk_kobo_export_only_applies_to_full_sync(self):
        from cps.kobo import sync_shelves
        from cps.shelf import set_tag_shelf_kobo_sync

        self.enable(self.admin_id)
        self.refresh()
        user = ub.session.get(ub.User, self.admin_id)
        shelves = ub.session.query(ub.Shelf).filter_by(user_id=user.id).all()
        individually_enabled = next(shelf for shelf in shelves if shelf.name == "Fiction")
        set_tag_shelf_kobo_sync(individually_enabled, True)
        token = SyncToken()

        def collections(selected_only=False):
            result = []
            sync_shelves(token, result, selected_only)
            return {kind: {item[kind]["Tag"]["Id"] for item in result if kind in item}
                    for kind in ("NewTag", "ChangedTag", "DeletedTag")}

        with app.test_request_context(), patch("cps.kobo.current_user", user), patch("cps.shelf.current_user", user), \
                patch("cps.db.current_user", user):
            self.assertEqual(collections()["NewTag"], {individually_enabled.uuid})
            bulk_ids = {shelf.uuid for shelf in shelves if not shelf.kobo_sync}
            user.kobo_export_tag_shelves = True
            ub.session.commit()
            self.assertEqual(collections()["NewTag"], bulk_ids)
            self.assertEqual(collections(), {"NewTag": set(), "ChangedTag": set(), "DeletedTag": set()})
            self.assertEqual(collections(selected_only=True)["DeletedTag"], bulk_ids)
            self.assertEqual(collections()["NewTag"], bulk_ids)

            user.kobo_export_tag_shelves = False
            ub.session.commit()
            self.assertEqual(collections()["DeletedTag"], bulk_ids)
            self.assertTrue(individually_enabled.kobo_sync)
            self.assertTrue(all(not shelf.kobo_sync for shelf in shelves if shelf.uuid in bulk_ids))

    def test_disappearing_bulk_exported_shelf_is_removed_from_kobo(self):
        from cps.kobo import sync_shelves

        self.enable(self.admin_id)
        self.refresh()
        user = ub.session.get(ub.User, self.admin_id)
        user.kobo_export_tag_shelves = True
        ub.session.commit()
        shelf = ub.session.query(ub.Shelf).filter_by(user_id=user.id, calibre_tag_id=2).one()
        shelf_uuid = shelf.uuid
        token = SyncToken()
        with app.test_request_context(), patch("cps.kobo.current_user", user), patch("cps.shelf.current_user", user), \
                patch("cps.db.current_user", user):
            sync_shelves(token, [])
            self.assertFalse(shelf.kobo_sync)
            self.assertIsNotNone(shelf.calibre_tag_kobo_added)

            with closing(sqlite3.connect(self.library)) as library, library:
                library.execute("DELETE FROM books_tags_link WHERE tag=2")
            self.refresh()
            result = []
            sync_shelves(token, result)
            self.assertEqual(result[0]["DeletedTag"]["Tag"]["Id"], shelf_uuid)
