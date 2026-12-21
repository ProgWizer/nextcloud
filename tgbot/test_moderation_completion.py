import unittest
from processing_failure import validate_moderation_completion as validate,ModerationFailure
class CompletionTests(unittest.TestCase):
 def test_valid(self):validate({'done_reason':'stop','prompt_eval_count':4000})
 def test_output_is_not_context(self):
  with self.assertRaises(ModerationFailure) as e:validate({'done_reason':'length','prompt_eval_count':4000})
  self.assertEqual(e.exception.code,'moderation_output_limit')
 def test_context(self):
  with self.assertRaises(ModerationFailure) as e:validate({'done_reason':'stop','prompt_eval_count':7000})
  self.assertEqual(e.exception.code,'moderation_context')
 def test_missing_metadata(self):
  for v in [{'done_reason':'stop'},{'prompt_eval_count':4000},{'done_reason':'stop','prompt_eval_count':True}]:
   with self.assertRaises(ModerationFailure) as e:validate(v)
   self.assertEqual(e.exception.code,'moderation_metadata')
 def test_early_stop(self):
  with self.assertRaises(ModerationFailure) as e:validate({'done_reason':'cancelled','prompt_eval_count':4000})
  self.assertEqual(e.exception.code,'moderation_completion')
if __name__=='__main__':unittest.main()
