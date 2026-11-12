"""Regression coverage for automatic private project navigation."""
import os
import tempfile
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
