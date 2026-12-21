import unittest
from unittest.mock import patch, AsyncMock
import meeting_record as mr
import web_templates as styles
import openai_pipeline as pipeline


class Records(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.items = list(mr.presets())
        self.item = dict(id="sample", status="passed", source_name="Demo", created_at=1797422400,
                         duration=60, checked_text="00:00 Test </transcript>", raw_text="PRIVATE")

    def test_inputs(self):
        self.assertEqual(len(self.items), 7)
        for name, style in self.items:
            self.assertEqual(styles.valid(name), name)
            self.assertLess(len(style), 20000)
            p = mr.payload(self.item, style)
            self.assertFalse(p["store"])
            self.assertEqual(p["input"].count("</transcript>"), 1)
            self.assertNotIn("PRIVATE", p["input"])
            self.assertNotIn("{{", p["input"])
            self.assertIn("date: 2026-12-16", p["input"])
            self.assertEqual(p["instructions"].count("## Module:"), int(mr.kind_of(style) != "sync"))
            self.assertIn("the main language of the meeting", p["instructions"])
        self.assertIsNone(mr.kind_of("old style"))
        with self.assertRaises(ValueError):
            mr.payload(dict(self.item, status="failed"), self.items[0][1])
        with self.assertRaises(ValueError):
            mr.adapt("# Truncated")
        with self.assertRaises(ValueError):
            mr.kind_of(mr.PREFIX + "bad -->")

    async def test_preserve_existing(self):
        with patch.object(styles, "catalog", AsyncMock(return_value=[self.items[0][0]])), \
             patch.object(styles, "create", AsyncMock()) as create:
            await mr.install()
            self.assertEqual(create.await_count, 6)
            self.assertNotIn(self.items[0][0], [c.args[0]["name"] for c in create.await_args_list])

    async def test_edited_template_and_renderers(self):
        sample = (mr.ROOT / "example_record.md").read_text(encoding="utf-8").split("-->")[1].strip()
        draft = mr.adapt(sample)
        style = self.items[1][1] + "\nCustom instruction"
        with patch.object(styles, "selected", return_value="Копия"), \
             patch.object(styles, "read", AsyncMock(return_value={"text": style})), \
             patch.object(mr, "generate", AsyncMock(return_value=(draft, {}))) as generate, \
             patch("protocol_history.record") as record:
            result, _ = await styles.generate(pipeline, self.item)
            generate.assert_awaited_once_with(self.item, style)
            record.assert_called_once()
            output = pipeline.render_recording_summary(result)
            self.assertEqual(output, pipeline.render_draft_markdown(result, {}))
            self.assertIn("Копия", output)
            self.assertTrue(output.endswith(sample))
            self.assertEqual(result["tasks"], [])
            self.assertEqual(styles.active_prompt.get(), "")
