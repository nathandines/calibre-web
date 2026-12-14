from collections import defaultdict
from datetime import datetime, timezone
from threading import Lock
from time import monotonic

from flask_babel import lazy_gettext as N_
from sqlalchemy import text

from cps import app, calibre_db, constants, db, ub
from cps.services.worker import CalibreTask, WorkerThread


_queue_lock = Lock()
_refresh_queued = False
_last_reconnect_refresh = float("-inf")


def queue_tag_shelf_refresh(from_public_reconnect=False):
    global _refresh_queued, _last_reconnect_refresh
    with _queue_lock:
        now = monotonic()
        if _refresh_queued or (from_public_reconnect and now - _last_reconnect_refresh < 30):
            return
        _refresh_queued = True
        if from_public_reconnect:
            _last_reconnect_refresh = now
        try:
            WorkerThread.add(None, TaskRefreshTagShelves(), hidden=from_public_reconnect)
        except Exception:
            _refresh_queued = False
            raise


class TaskRefreshTagShelves(CalibreTask):
    def __init__(self):
        super().__init__(N_("Refreshing shelves from Calibre tags"))

    @property
    def name(self):
        return "Refresh Tag Shelves"

    @property
    def is_cancellable(self):
        return False

    def run(self, worker_thread):
        global _refresh_queued
        with _queue_lock:
            # The worker is serial; allow one follow-up if settings change
            # while this task is already running.
            _refresh_queued = False
        with app.app_context():
            refresh_tag_shelves()
        self._handleSuccess()


def refresh_tag_shelves():
    settings = ub.init_db_thread()
    try:
        user_ids = [user_id for (user_id,) in settings.query(ub.User.id)
                    .filter(ub.User.mirror_calibre_tags, ub.User.role.op("&")(constants.ROLE_ANONYMOUS) == 0)]
        settings.rollback()
        for user_id in user_ids:
            with settings.begin():
                # Serialize with a simultaneous profile edit or a refresh
                # in another process before reading and updating membership.
                settings.execute(text("BEGIN IMMEDIATE"))
                user = settings.get(ub.User, user_id)
                if user is not None and user.mirror_calibre_tags:
                    library_id, names, books = read_tag_memberships(user)
                    align_tag_shelves(settings, user_id, library_id, names, books)
    finally:
        engine = settings.bind
        settings.close()
        engine.dispose()


def read_tag_memberships(user):
    catalogue = calibre_db.connect(read_only=True)
    if catalogue is None:
        raise RuntimeError("Cannot refresh tag shelves: Calibre library is unavailable")
    try:
        # Read the library ID and memberships from one freshly opened snapshot.
        catalogue.execute(text("BEGIN"))
        library_id = catalogue.query(db.Library_Id.uuid).scalar()
        if not library_id:
            raise RuntimeError("Cannot refresh tag shelves: Calibre library has no ID")
        archived = (catalogue.query(ub.ArchivedBook.book_id)
                    .filter_by(user_id=user.id, is_archived=True))
        rows = (catalogue.query(db.Tags.id, db.Tags.name, db.Books.id)
                .join(db.books_tags_link, db.books_tags_link.c.tag == db.Tags.id)
                .join(db.Books, db.Books.id == db.books_tags_link.c.book)
                .filter(calibre_db.common_filters(allow_show_archived=True, user=user))
                .filter(~archived.filter(ub.ArchivedBook.book_id == db.Books.id).exists())
                .order_by(db.Tags.id))
        names = {}
        books = defaultdict(set)
        for tag_id, name, book_id in rows:
            names[tag_id] = name
            books[tag_id].add(book_id)
        return library_id, names, books
    finally:
        engine = catalogue.bind
        catalogue.remove()
        engine.dispose()


def align_tag_shelves(settings, user_id, library_id, names, books):
    shelves = {}
    occupied = set()
    for shelf in settings.query(ub.Shelf).filter_by(user_id=user_id):
        if not shelf.is_tag_shelf:
            occupied.add(shelf.name.casefold())
        elif shelf.calibre_tag_library == library_id and shelf.calibre_tag_id in names:
            shelves[shelf.calibre_tag_id] = shelf
        else:
            if shelf.calibre_tag_kobo_added is not None:
                settings.add(ub.ShelfArchive(uuid=shelf.uuid, user_id=user_id))
            settings.delete(shelf)

    tag_names = {name.casefold() for name in names.values()}
    for tag_id, name in names.items():
        if name.casefold() in occupied:
            candidate = name + " (tag)"
            number = 2
            while candidate.casefold() in occupied or candidate.casefold() in tag_names:
                candidate = f"{name} (tag {number})"
                number += 1
            name = candidate
        occupied.add(name.casefold())

        shelf = shelves.get(tag_id)
        if shelf is None:
            shelf = ub.Shelf(name=name, user_id=user_id, is_public=0, kobo_sync=False,
                             calibre_tag_id=tag_id, calibre_tag_library=library_id)
            settings.add(shelf)
        reconcile_tag_shelf(settings, shelf, name, books[tag_id])


def reconcile_tag_shelf(settings, shelf, name, desired):
    existing = {member.book_id: member for member in shelf.books}
    added = desired.difference(existing)
    removed = existing.keys() - desired
    if shelf.name == name and not added and not removed:
        return

    for book_id in removed:
        settings.delete(existing[book_id])
    last_order = max((member.order or 0 for member in existing.values()), default=0)
    for order, book_id in enumerate(sorted(added), last_order + 1):
        shelf.books.append(ub.BookShelf(book_id=book_id, order=order))
    shelf.name = name
    shelf.last_modified = datetime.now(timezone.utc)
