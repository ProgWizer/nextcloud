from test_oidc_access import Access
class StatusHTTP(Access):
 async def test_roles_and_no_cache(self):
  for name in ['alice','admin']:
   response=await self.client.get('/api/activity',headers=self.headers(name))
   self.assertEqual(response.status,200)
   self.assertIn('no-store',response.headers.get('Cache-Control',''))
   value=await response.json()
   self.assertEqual('technical' in value['overview'],name=='admin')
