import os
import re
from contextlib import ExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import folder_wiki as fw
import project_wiki as pw
import workflow_store as store
READ_REVIEW = fw.reviewed_text


class FolderWikiTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(self.temp.name) / "state.db")}))
        store.initialize()
        fw.initialize()
        self.collectives = []
        self.pages = {}
        self.docs = {}
        self.next_id = 100
        self.protocol = "# Протокол встречи\n\n## Краткие итоги\nОбсудили план.\n\n## Задачи встречи\nПоручений нет."
        self.calls = []
        for obj, name, value in (
            (fw.identity, "service_scope", lambda: nullcontext()),
            (fw.identity, "credentials", lambda: SimpleNamespace(base="https://cloud.test", uid="bot")),
            (fw.nc, "list_collectives", AsyncMock(side_effect=lambda **kw: list(self.collectives))),
            (fw.nc, "create_collective", self.create_collective),
            (fw.nc, "_json", self.json),
            (fw.nc, "_request", self.request),
            (fw.nc, "_public_url", lambda path: "https://cloud.test" + path),
            (fw.nc, "material_sources", AsyncMock(return_value=[{"label": "Запись", "url": "https://cloud.test/f/7"}])),
            (pw, "_pages", AsyncMock(side_effect=lambda cid: list(self.pages[cid]))),
            (pw.summary, "wiki_snapshot", self.snapshot),
            (fw, "_members", AsyncMock()),
            (fw, "reviewed_text", AsyncMock(side_effect=lambda item: self.protocol)),
            (fw, "folder_link", AsyncMock(return_value='https://cloud.test/f/800')),
        ):
            self.stack.enter_context(patch.object(obj, name, value))
        self.collectives.append({"id": 1, "name": "Проект — Эксперимент", "level": 9})
        self.pages[1] = []
        self.page(1, 0, "Проект — Эксперимент", "Readme.md")

    def page(self, cid, parent, title, file_name=None):
        self.next_id += 1
        page = {"id": self.next_id, "parentId": parent, "title": title, "fileName": file_name or title + ".md"}
        self.pages[cid].append(page)
        self.docs[page["id"]] = ""
        return page

    async def create_collective(self, name, **kwargs):
        collective = {"id": max(self.pages, default=0) + 1, "name": name, "level": 9}
        self.collectives.append(collective)
        self.pages[collective["id"]] = []
        self.page(collective["id"], 0, name, "Readme.md")
        return collective

    async def json(self, method, path, *, json_data=None):
        self.calls.append((method, path, json_data))
        if path.endswith("/collectives/trash"):
            return {"collectives": []}
        cid, page_id = map(int, re.search(r"collectives/(\d+)/pages/(\d+)", path).groups())
        if method == "POST":
            return {"page": self.page(cid, page_id, json_data["title"])}
        if method == "GET":
            found = next((p for p in self.pages[cid] if p["id"] == page_id), None)
            if not found:
                raise fw.nc.NextcloudError("Not found", status=404)
            return {"page": found}
        if "/to/" in path:
            target = int(path.rsplit("/", 1)[1])
            descendants = {page_id}
            while True:
                added = {p["id"] for p in self.pages[cid] if p["parentId"] in descendants}
                if added <= descendants:
                    break
                descendants |= added
            moving = [p for p in self.pages[cid] if p["id"] in descendants]
            self.pages[cid] = [p for p in self.pages[cid] if p["id"] not in descendants]
            for page in moving:
                if page["id"] == page_id:
                    page["parentId"] = json_data["parentId"]
            self.pages[target].extend(moving)
            return {}
        page = next(p for p in self.pages[cid] if p["id"] == page_id)
        page["title"] = json_data["title"]
        return {"page": page}

    async def snapshot(self, entry):
        ident = entry["page"]["id"]
        return {"text": self.docs[ident], "path": str(ident), "version": '"test-version"'}

    async def request(self, method, path, *, data, **kwargs):
        self.assertEqual(method, "PUT")
        self.docs[int(path)] = data.decode()
        return 204, b""

    def item(self, project="Эксперимент"):
        ident = store.create_material(101, "Новое событие", "meeting")
        folder = f"Транскрибатор_тест/Записи и встречи/{project}/19-11-2026/Новое событие — 12:25"
        return store.get_material(ident, 101) | {"status": "passed", "storage_folder": folder, "protocol_text": self.protocol,
            "raw_text": "Исходная речь.", "checked_text": "Проверенная речь.", "cloud_saved": 1}

    async def test_two_meetings_share_project_and_repeated_sync_does_not_create_duplicates(self):
        first, second = self.item(), self.item()
        url = await fw.synchronize_one(first)
        await fw.synchronize_one(second)
        pages = sum(map(len, self.pages.values()))
        self.assertEqual(await fw.synchronize_one(first), url)
        self.assertEqual(sum(map(len, self.pages.values())), pages)
        self.assertEqual(len(self.collectives), 1)
        self.assertEqual(self.collectives[0]["name"], "Проект — Эксперимент")
        titles = [p["title"] for p in self.pages[1]]
        self.assertTrue(any("19-11-2026 12:25" in title for title in titles))
        self.assertTrue(all(first["id"] not in title for title in titles))
        self.assertIn("Оригинальная расшифровка", titles)
        self.assertIn("Проверенная расшифровка", titles)
        self.assertIn("Поручения", titles)
        self.assertTrue(any('Папка проекта в Nextcloud' in body and 'Папка встречи в Nextcloud' in body for body in self.docs.values()))

    async def test_project_change_moves_page_tree_and_refreshes_both_indexes(self):
        item = self.item()
        first_url = await fw.synchronize_one(item)
        old_page_ids = {p["id"] for p in self.pages[1]}
        await self.create_collective("Проект — Логистика")
        moved = item | {"storage_folder": item["storage_folder"].replace("/Эксперимент/", "/Логистика/")}
        new_url = await fw.synchronize_one(moved)
        self.assertNotEqual(first_url, new_url)
        self.assertIn(first_url.split("fileId=")[1], new_url)
        self.assertTrue(any("/to/" in path for _, path, _ in self.calls))
        self.assertTrue(old_page_ids & {p["id"] for p in self.pages[2]})
        self.assertNotIn(first_url, self.docs[self.pages[1][0]["id"]])
        self.assertIn(new_url, self.docs[self.pages[2][0]["id"]])
        self.assertEqual(fw.meeting_link(moved), new_url)

    async def test_missing_project_publishes_under_inbox(self):
        await fw.synchronize_one(self.item("Входящие"))
        self.assertEqual(self.collectives[-1]["name"], "Входящие")

    async def test_project_in_trash_is_preserved_and_meeting_goes_to_inbox(self):
        old = self.collectives[0]
        pw._save_shared_section("https://cloud.test", "bot", 5, old["id"], self.pages[old["id"]][0]["id"], "Эксперимент")
        self.collectives.clear()
        async def api(method, path, **kwargs):
            if path.endswith("/collectives/trash"):
                return {"collectives": [old]}
            return await self.json(method, path, **kwargs)
        with patch.object(fw.nc, "_json", new=AsyncMock(side_effect=api)) as requests:
            collective = await fw._project_collective(("https://cloud.test", "bot"), "Эксперимент", old["name"])
        self.assertNotEqual(collective["id"], old["id"])
        self.assertEqual(collective["name"], "Входящие")
        self.assertFalse(any(call.args[0] in {"PATCH", "DELETE"} for call in requests.await_args_list))
        self.assertEqual(len(self.collectives), 1)

    async def test_numbered_section_is_not_used_when_original_project_is_editable(self):
        item = self.item()
        original = await self.create_collective("Проект — Эксперимент2")
        root = self.pages[original["id"]][0]
        container = self.page(original["id"], root["id"], "Встречи и записи")
        key = ("https://cloud.test", "bot")
        pw._save_shared_section(*key, 5, original["id"], root["id"], "Эксперимент")
        pw._remember(key, "folder-section:Эксперимент", original["name"], original["id"])
        meeting = await pw._child(key, original, container["id"], "folder-meeting:" + item["id"],
                                  "19-11-2026 12:25 — Новое событие", self.pages[1], AsyncMock())
        link = await fw.synchronize_one(item)
        self.assertIn(str(meeting["id"]), link)
        self.assertTrue(any(p["id"] == meeting["id"] for p in self.pages[1]))
        self.assertFalse(any(p["id"] == meeting["id"] for p in self.pages[2]))
        self.assertEqual(self.docs[root["id"]], "")

    async def test_saved_review_edits_refresh_same_page(self):
        item = self.item()
        url = await fw.synchronize_one(item)
        before = len(self.pages[1])
        self.protocol = self.protocol.replace("Обсудили план.", "Организатор исправил итоги.")
        self.assertEqual(await fw.synchronize_one(item), url)
        self.assertEqual(len(self.pages[1]), before)
        self.assertTrue(any("Организатор исправил итоги." in text for text in self.docs.values()))

    async def test_incomplete_material_does_not_publish(self):
        self.assertIsNone(await fw.synchronize_one(self.item() | {"cloud_saved": 0}))
        self.assertEqual(len(self.collectives), 1)

    async def test_button_uses_short_native_id_url_for_existing_long_link(self):
        item = self.item()
        with store._connect() as db:
            db.execute("""INSERT INTO folder_meeting_wiki
                (server,material_id,project,collective_id,page_id,title,url)
                VALUES('https://cloud.test',?,'Эксперимент',11,9126,'Название встречи',?)""",
                (item["id"], "https://cloud.test/apps/collectives/very-long-project/very-long-meeting?fileId=9126"))
        url = fw.meeting_link(item)
        self.assertEqual(url, "https://cloud.test/apps/collectives/c-11/p-9126?fileId=9126")
        self.assertNotIn("%", url)
        self.assertNotIn("very-long", url)

    async def test_readonly_project_falls_back_to_inbox_without_numbered_alias(self):
        self.collectives[0]["canEdit"] = False
        await fw.synchronize_one(self.item())
        self.assertEqual(self.collectives[-1]["name"], "Входящие")
        self.assertFalse(any(c["name"].endswith("Эксперимент2") for c in self.collectives))

    async def test_wiki_edits_are_used_for_publication_and_preserved_on_future_sync(self):
        item = self.item()
        await fw.synchronize_one(item)
        with store._connect() as db:
            page_id = db.execute("SELECT page_id FROM folder_meeting_wiki WHERE material_id=?", (item["id"],)).fetchone()[0]
        self.docs[page_id] = self.docs[page_id].replace("Обсудили план.", "Итоги исправлены в Wiki.")
        self.docs[page_id] += "\n\n## Примечание организатора\nСохранить эту заметку.\n"
        with patch.object(fw, "reviewed_text", READ_REVIEW):
            source = await fw.reviewed_text(item)
            self.assertIn("Итоги исправлены в Wiki.", source)
            await fw.synchronize_one(item)
            await fw.synchronize_one(item)
        self.assertIn("Итоги исправлены в Wiki.", self.docs[page_id])
        self.assertIn("Сохранить эту заметку.", self.docs[page_id])
        self.assertTrue(any("Итоги исправлены в Wiki." in self.docs[p["id"]]
                            for p in self.pages[1] if p["title"] == "Краткие итоги"))
class FolderNavigationTests(IsolatedAsyncioTestCase):
    async def test_folder_id_comes_only_from_matching_successful_collection_response(self):
        body=b'''<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:response>
        <d:href>/nextcloud/remote.php/dav/files/bot/project/</d:href><d:propstat><d:prop>
        <d:resourcetype><d:collection/></d:resourcetype><oc:fileid>812</oc:fileid>
        </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>'''
        with patch.object(fw.identity,'service_scope',return_value=nullcontext()), \
             patch.object(fw.identity,'credentials',return_value=SimpleNamespace(base='https://cloud.test/nextcloud',uid='bot')), \
             patch.object(fw.nc,'_request',new=AsyncMock(return_value=(207,body))), \
             patch.object(fw.nc,'file_browser_url',side_effect=lambda ident:'https://cloud.test/f/'+ident):
            self.assertEqual(await fw.folder_link('project'),'https://cloud.test/f/812')
            self.assertIsNone(await fw.folder_link('different'))
