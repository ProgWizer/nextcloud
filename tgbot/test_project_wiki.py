"""Regression coverage for automatic private project navigation."""
import os
import tempfile
from urllib.parse import parse_qs
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import identity
import project_wiki as auto
import workflow_store as store


class ProjectWikiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(temp.name) / "state.sqlite3"),
                                                   "NEXTCLOUD_PUBLIC_URL": "https://cloud.example"}))
        store.initialize()
        self.allowed = lambda: {1, 2}
        self.sections, self.pages, self.docs = {}, {}, {}
        self.boards = {1: {5: "Логистика", 6: "Welcome to Nextcloud Deck!"}, 2: {7: "Закупки"}}
        self.created = 0
        self.drop_response = False
        self.private = True

        def actor():
            return SimpleNamespace(base="https://cloud.example", uid=f'user-{identity.actor_id()}')

        def page(section, parent, title, filename="Readme.md"):
            self.created += 1
            entry = {"id": self.created + 100, "parentId": parent, "title": title, "fileName": filename}
            self.pages.setdefault(section, []).append(entry)
            self.docs[entry["id"]] = (f"# {title}\n", 1)
            return entry

        async def create_section(name):
            user = identity.actor_id()
            section = {"id": user, "name": name, "level": 9}
            self.sections[user] = section
            page(user, 0, name)
            return section

        async def catalogue(section):
            return [{"collective": self.sections[section], "page": p} for p in self.pages[section]], []

        async def create_page(method, path, *, json_data):
            self.assertEqual(method, "POST")
            section, parent = (int(path.split("/")[-3]), int(path.split("/")[-1]))
            self.assertEqual(section, identity.actor_id())
            entry = page(section, parent, json_data["title"], json_data["title"] + ".md")
            if self.drop_response:
                self.drop_response = False
                raise auto.nc.NextcloudError("Синтетическая потеря ответа")
            return {"page": entry}

        async def snapshot(entry):
            ident = entry["page"]["id"]
            text, version = self.docs[ident]
            return {"text": text, "path": ident, "version": f'"{version}"'}

        async def put(method, path, *, data, extra_headers, expected):
            self.assertEqual(method, "PUT")
            _, version = self.docs[path]
            self.assertEqual(extra_headers["If-Match"], f'"{version}"')
            self.docs[path] = data.decode(), version + 1

        def registration(user, board, collective, page_id):
            self.assertEqual(identity.actor_id(), user)
            self.registrations.add((user, board, collective, page_id))

        self.registrations = set()
        for obj, method, replacement in (
            (identity, "credentials", actor), (identity, "validate_current", AsyncMock(side_effect=actor)),
            (identity, "binding", lambda user: {"uid": f"user-{user}"}),
            (auto.nc, "list_collectives", AsyncMock(side_effect=lambda **kw: [self.sections[identity.actor_id()]]
                                                   if identity.actor_id() in self.sections else [])),
            (auto.nc, "create_collective", create_section), (auto.wiki, "catalogue", catalogue),
            (auto.nc, "list_boards", AsyncMock(side_effect=lambda **kw: [{"id": i, "title": t}
                for i, t in self.boards[identity.actor_id()].items()])),
            (auto.nc, "list_stacks", AsyncMock(return_value=[])),
            (auto.nc, "_json", create_page), (auto.nc, "_request", put),
            (auto.summary, "related_materials", AsyncMock(return_value=([], []))),
            (auto.summary, "wiki_snapshot", snapshot), (auto.recordings, "register", registration),
            (auto.recordings, "private_section", AsyncMock(side_effect=lambda *args: self.private)),
        ):
            stack.enter_context(patch.object(obj, method, replacement))

    def content(self, user, title):
        if title == auto.NAME:
            title = self.sections[user]["name"]
        page = next(p for p in self.pages[user] if p["title"] == title)
        return self.docs[page["id"]][0]

    async def test_bootstraps_personal_projects_and_removes_revoked_links(self):
        await auto.synchronize(1, self.allowed)
        await auto.synchronize(2, self.allowed)
        initial = self.created
        await auto.synchronize(1, self.allowed)
        self.assertEqual(self.created, initial)
        self.assertIn("[Логистика]", self.content(1, auto.NAME))
        self.assertNotIn("Welcome", self.content(1, auto.NAME))
        self.assertNotEqual(self.sections[1]["name"], self.sections[2]["name"])
        self.assertNotIn("Логистика", self.content(2, auto.NAME))
        self.assertEqual({record[:3] for record in self.registrations}, {(1, 5, 1), (2, 7, 2)})
        self.boards[1] = {8: "Доставка"}
        await auto.synchronize(1, self.allowed)
        self.assertIn("[Доставка]", self.content(1, auto.NAME))
        self.assertNotIn("[Логистика]", self.content(1, auto.NAME))
        self.assertNotIn("/board/5", self.content(1, "Проект — Логистика"))

    async def test_lost_post_is_recovered_without_creating_a_duplicate(self):
        self.drop_response = True
        await auto.synchronize(1, self.allowed)
        self.assertEqual(self.created, 2)
        await auto.synchronize(1, self.allowed)
        self.assertEqual(self.created, 3)
        self.assertIn("[Логистика]", self.content(1, auto.NAME))

    async def test_existing_common_name_stays_with_its_owner(self):
        auto._remember(("https://cloud.example", "user-1"), "section", auto.NAME, 3)
        auto._remember(("https://cloud.example", "user-2"), "section", auto.NAME)
        await auto.synchronize(2, self.allowed)
        self.assertEqual(self.sections[2]["name"], f"{auto.NAME} — user-2")
        self.assertEqual(auto._row(("https://cloud.example", "user-1"), "section")["remote_id"], 3)

    async def test_shared_section_never_gets_automatic_links(self):
        self.private = False
        await auto.synchronize(1, self.allowed)
        self.assertEqual(len(self.pages[1]), 1)
        self.assertFalse(self.registrations)
        with identity.acting_as(1):
            self.assertIsNone(await auto.home_link())

    async def test_shared_circle_tracks_only_the_verified_board_roster(self):
        collective = {"id": 55, "circleId": "circle-55"}
        members = [{"id": "bot-member", "userId": "meeting_bot", "level": 9}]
        requests = []

        async def list_members(_collective):
            return [dict(member) for member in members]

        async def request(method, path, *, data=None, extra_headers=None, expected=()):
            requests.append((method, path, data, expected))
            if method == "POST":
                form = parse_qs(data.decode())
                uid = form["userId"][0]
                members.append({"id": f"member-{uid}", "userId": uid, "level": 1})
            elif method == "DELETE":
                member_id = path.rsplit("/", 1)[-1]
                members[:] = [member for member in members if member["id"] != member_id]

        with patch.object(auto, "_circle_members", new=AsyncMock(side_effect=list_members)), \
             patch.object(auto.nc, "_request", new=AsyncMock(side_effect=request)):
            self.assertTrue(await auto._sync_circle_members(
                collective, "https://cloud.example", "meeting_bot", 55, {"alice", "bob"}))
            self.assertTrue(await auto._sync_circle_members(
                collective, "https://cloud.example", "meeting_bot", 55, {"bob"}))

        self.assertEqual({member["userId"] for member in members}, {"meeting_bot", "bob"})
        self.assertEqual([item[0] for item in requests], ["POST", "POST", "DELETE"])
        self.assertTrue(requests[-1][1].endswith("/member-alice"))
        with store._connect() as db:
            managed = {row[0] for row in db.execute(
                "SELECT uid FROM project_wiki_managed_members WHERE board_id=55")}
        self.assertEqual(managed, {"bob"})

    async def test_unmanaged_circle_members_block_project_wiki_changes(self):
        collective = {"id": 56, "circleId": "circle-56"}
        members = [{"id": "bot-member", "userId": "meeting_bot", "level": 9},
                   {"id": "external-member", "userId": "unverified"}]
        with patch.object(auto, "_circle_members", new=AsyncMock(return_value=members)), \
             patch.object(auto.nc, "_request", new=AsyncMock()) as request:
            self.assertFalse(await auto._sync_circle_members(
                collective, "https://cloud.example", "meeting_bot", 56, {"alice"}))
        request.assert_not_awaited()

    async def test_saved_project_wiki_must_still_be_editable(self):
        auto._save_shared_section("https://cloud.example", "meeting_bot", 57, 99, 100, "Логистика")
        with patch.object(auto.nc, "create_collective", new=AsyncMock()) as create:
            result = await auto._shared_project_collective(
                "https://cloud.example", "meeting_bot", 57, "Логистика",
                [{"id": 99, "name": "Проект — Логистика", "level": 1}])
        self.assertIsNone(result)
        create.assert_not_awaited()

    async def test_saved_project_wiki_repairs_only_known_duplicate_prefix(self):
        auto._save_shared_section("https://cloud.example", "meeting_bot", 59, 99, 100,
                                  "Проект — qwe")
        updated = {"id": 99, "name": "Проект — qwe", "circleId": "circle-99", "level": 9}
        with patch.object(auto.nc, "_request", new=AsyncMock()) as request, \
             patch.object(auto.nc, "list_collectives", new=AsyncMock(return_value=[updated])):
            result = await auto._shared_project_collective(
                "https://cloud.example", "meeting_bot", 59, "Проект — qwe",
                [{"id": 99, "name": "Проект — Проект — qwe", "circleId": "circle-99", "level": 9}])

        self.assertEqual(result["name"], "Проект — qwe")
        request.assert_awaited_once_with(
            "PUT", "/ocs/v2.php/apps/circles/circles/circle-99/name",
            json_data={"value": "Проект — qwe"})

    def test_duplicate_board_names_get_distinct_shared_wiki_names(self):
        self.assertEqual(auto._unique_project_names({5: "Логистика", 6: "Логистика", 7: "Доставка"}),
                         {5: "Проект — Логистика (1)", 6: "Проект — Логистика (2)",
                          7: "Проект — Доставка"})

    def test_shared_project_name_does_not_repeat_prefix(self):
        self.assertEqual(auto._project_collective_name("qwe"), "Проект — qwe")
        self.assertEqual(auto._project_collective_name("Проект — qwe"), "Проект — qwe")

    async def test_shared_portal_runner_uses_synchronous_service_scope(self):
        events = []

        class Scope:
            def __enter__(self):
                events.append("enter")

            def __exit__(self, *_):
                events.append("exit")

        async def sync(allowed):
            self.assertIs(allowed, self.allowed)
            events.append("sync")

        with patch.object(auto.identity, "service_scope", return_value=Scope()), \
             patch.object(auto, "synchronize_shared_portal", new=AsyncMock(side_effect=sync)) as run:
            await auto._synchronize_shared_portal_once(self.allowed)

        run.assert_awaited_once_with(self.allowed)
        self.assertEqual(events, ["enter", "sync", "exit"])

    async def test_deck_service_access_is_verified_as_read_only(self):
        actor_board = {"id": 58, "title": "Логистика", "owner": {"uid": "alice"},
                       "permissions": {"PERMISSION_MANAGE": True},
                       "acl": [{"id": 4, "type": 0, "participant": {"uid": "meeting_bot"},
                                "permissionEdit": True, "permissionShare": False,
                                "permissionManage": False}]}
        service_board = {"id": 58, "title": "Логистика", "owner": {"uid": "alice"},
                         "permissions": {"PERMISSION_READ": True, "PERMISSION_EDIT": False,
                                         "PERMISSION_SHARE": False, "PERMISSION_MANAGE": False}}

        async def boards(*, include_readonly=False):
            return [service_board if identity.actor_id() is None else actor_board]

        async def users(board_id):
            return [{"uid": "alice"}, {"uid": "meeting_bot"}]

        with identity.acting_as(1), \
             patch.object(auto.nc, "list_boards", new=AsyncMock(side_effect=boards)), \
             patch.object(auto.nc, "list_board_users", new=AsyncMock(side_effect=users)), \
             patch.object(auto.nc, "_json", new=AsyncMock(return_value=[])) as request:
            self.assertTrue(await auto.nc.ensure_board_reader(58, "meeting_bot"))
        request.assert_awaited_once_with("PUT", f"{auto.nc.DECK_PATH}/boards/58/acl/4", json_data={
            "permissionEdit": False, "permissionShare": False, "permissionManage": False,
        })
