"""Regression checks for context export in the private Nextcloud account."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import project_materials as materials


class ProjectMaterialsTests(unittest.IsolatedAsyncioTestCase):
    async def test_changed_file_is_never_exported(self):
        with (
            patch.object(materials.wiki, "corpus", new=AsyncMock(return_value={
                "documents": [], "warnings": [], "catalogue_token": "test"})),
            patch.object(materials.wiki_ui, "scope", return_value=None),
            patch.object(materials.nc, "_public_url", side_effect=lambda path: "https://internal.example" + path),
            patch.object(materials.nc, "_list_folder_files", new=AsyncMock(return_value=[
                {"name": "process.md", "size": 30}])),
            patch.object(materials, "read_file", new=AsyncMock(side_effect=[
                "Процесс согласования описан здесь.", "Доступная редакция изменилась."])),
            patch.object(materials.nc, "_request", new=AsyncMock()) as request,
        ):
            with self.assertRaisesRegex(ValueError, "Файл изменился"):
                await materials.export_context(13, "согласование", "Общее")
            request.assert_not_awaited()

    async def test_export_is_written_under_personal_dav_root(self):
        document = {"id": "1/2", "title": "Согласование", "text": "Процесс согласования описан здесь.",
                    "url": "https://internal.example/apps/collectives/p/2"}
        file_id = ElementTree.Element("{http://owncloud.org/ns}fileid")
        file_id.text = "42"
        with (
            patch.object(materials.wiki, "corpus", new=AsyncMock(return_value={
                "documents": [document], "warnings": [], "catalogue_token": "test"})),
            patch.object(materials.wiki_ui, "scope", return_value=None),
            patch.object(materials.wiki, "revalidate", new=AsyncMock()) as revalidate,
            patch.object(materials.identity, "validate_current", new=AsyncMock()),
            patch.object(materials.identity, "credentials", return_value=SimpleNamespace(uid="alice")),
            patch.object(materials.nc, "_request", new=AsyncMock()) as request,
            patch.object(materials.nc, "_file_properties", new=AsyncMock(return_value={file_id.tag: file_id})),
            patch.object(materials.nc, "file_browser_url", return_value="https://internal.example/f/42"),
        ):
            url, warnings = await materials.export_context(13, "согласование", "")
        self.assertEqual(url, "https://internal.example/f/42")
        self.assertEqual(warnings, [])
        revalidate.assert_awaited_once_with([document], None, "test")
        method, path = request.await_args.args
        self.assertEqual(method, "PUT")
        self.assertTrue(path.startswith("/remote.php/dav/files/alice/"))
        self.assertIn(document["url"], request.await_args.kwargs["data"].decode())
