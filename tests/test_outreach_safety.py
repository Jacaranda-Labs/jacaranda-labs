import datetime as dt
import unittest
from unittest.mock import patch
from growth import outreach as o

def lead():
 return {'venture':'deskos','domain':'example.test','title':'Example','email':'info@example.test',
         'reviewed_evidence':{'review_status':'human_verified','reviewer':'editor','quote':'We provide procurement advisory services.',
                              'url':'https://example.test/about','checked_at':o.iso()}}
def venture():return {'id':'deskos','name':'Bidfold','sells':'a free tender desk with scorecards and calculators','reply_phrase':'TENDERS','outreach_verified':True}

class OutreachSafety(unittest.TestCase):
 def test_human_attestation_must_be_recent_and_on_own_site(self):
  l=lead();self.assertTrue(o.review_ready(l,venture()))
  for update in ({'review_status':'unreviewed'}, {'reviewer':''}, {'url':'https://other.test/'},
                 {'url':'http://example.test/'}, {'quote':'unsupported'}, {'checked_at':'2020-01-01T00:00:00Z'}):
   m=lead();m['reviewed_evidence'].update(update);self.assertFalse(o.review_ready(m,venture()))
 def test_held_ventures_and_unapproved_profile_fail_closed(self):
  self.assertFalse(o.review_ready(lead(),{'name':'Bidfold'}))
  for v in ('open-practice','openpractice','kiln'):
   l=lead();l['venture']=v;self.assertFalse(o.review_ready(l,venture()))
 def test_packaging_is_bidfold_and_not_i_built(self):
  subj,body=o.touch_copy(lead(),venture(),1,'')
  self.assertIn('Bidfold offers',body);self.assertNotIn('I built',body);self.assertNotIn('http',body)
  self.assertIn('procurement advisory services',body);self.assertIn('STOP',body)
 def test_dry_run_writes_no_freebie_or_mail(self):
  with patch.object(o,'load_leads',return_value=[lead()]),patch.object(o,'venture_of',return_value=venture()),\
       patch.object(o,'next_due',return_value=[{'channel':'email','step':1}]),\
       patch.object(o,'rails',return_value={'email':{'can_send':True}}),\
       patch.object(o,'write_freebie',side_effect=AssertionError('public write')),\
       patch.object(o,'send_one',side_effect=AssertionError('sent')):
   self.assertEqual(o.run(dry=True),0)
 def test_followup_is_held_without_publishing_or_sending(self):
  with patch.object(o,'load_leads',return_value=[lead()]),patch.object(o,'venture_of',return_value=venture()),\
       patch.object(o,'next_due',return_value=[{'channel':'email','step':2}]),\
       patch.object(o,'rails',return_value={'email':{'can_send':True}}),patch.object(o,'in_window',return_value=True),\
       patch.object(o,'write_freebie',side_effect=AssertionError('public write')),\
       patch.object(o,'send_one',side_effect=AssertionError('sent')):
   self.assertEqual(o.run(),0)
 def test_unreviewed_lead_produces_no_jobs(self):
  l=lead();del l['reviewed_evidence']
  with patch.object(o,'load_leads',return_value=[l]),patch.object(o,'venture_of',return_value=venture()),\
       patch.object(o,'next_due',side_effect=AssertionError('must be held')),patch.object(o,'rails',return_value={}):
   self.assertEqual(o.run(dry=True),0)
 def test_first_touch_is_also_held_without_send(self):
  with patch.object(o,'load_leads',return_value=[lead()]),patch.object(o,'venture_of',return_value=venture()),\
       patch.object(o,'next_due',return_value=[{'channel':'email','step':1}]),\
       patch.object(o,'rails',return_value={'email':{'can_send':True}}),patch.object(o,'in_window',return_value=True),\
       patch.object(o,'send_one',side_effect=AssertionError('sent')):
   self.assertEqual(o.run(),0)
 def test_manual_draft_does_not_write_to_public_repo(self):
  with patch.object(o,'load_leads',return_value=[lead()]),patch.object(o,'venture_of',return_value=venture()),\
       patch.object(o,'write_freebie',side_effect=AssertionError('public freebie')),\
       patch.object(o,'draft_file',side_effect=AssertionError('public draft')):
   self.assertEqual(o.draft('example.test'),2)
if __name__=='__main__':unittest.main()
