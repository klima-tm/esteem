import json,tempfile,unittest,uuid
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError,URLError
from app import Flow,SOURCE,validate
from errors import Offline,Unavailable,Uncertain
class CRM:
 def __init__(self):self.records={};self.calls=[];self.fail_update=False
 def call(self,m,p):
  self.calls.append(m)
  if m=='crm.deal.add':
   i=len(self.records)+1;self.records[i]=p['fields'].copy();return i
  if m=='crm.deal.get':return self.records[p['id']]
  if m=='crm.deal.update':
   if self.fail_update:raise TimeoutError()
   self.records[p['id']].update(p['fields']);return True
  if m=='crm.timeline.comment.add':return 1
  raise AssertionError(m)
class Tests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'state.db';self.crm=CRM();self.calls=[]
  self.flow=Flow(self.path,self.crm,lambda p:'Здравствуйте! Это тест.',self.attempt)
  self.key=str(uuid.uuid4());self.data={'name':'Tester','phone':'+12025550123','inquiry':'Test bag'}
 def tearDown(self):self.temp.cleanup()
 def attempt(self,*args):self.calls.append(args);return 'receipt'
 def test_repeated_submission_and_process_send_once(self):
  self.flow.submit(self.key,self.data);self.flow.submit(self.key,self.data)
  self.flow.process(self.key);self.flow.process(self.key)
  self.assertEqual(len(self.calls),1);self.assertEqual(len(self.crm.records),1)
  self.assertEqual(self.flow.get(self.key)['status'],'sent')
 def test_fallback_only_on_definitive_rejection(self):
  def attempt(channel,*a):
   self.calls.append(channel)
   if channel!='max':raise Unavailable('not found')
   return 'max-receipt'
  self.flow.attempt=attempt;self.flow.submit(self.key,self.data);self.flow.process(self.key)
  self.assertEqual(self.calls,['telegram','whatsapp','max']);self.assertEqual(self.flow.get(self.key)['status'],'sent')
 def test_offline_whatsapp_falls_back_to_max(self):
  def attempt(channel,*a):
   self.calls.append(channel)
   if channel=='telegram':raise Unavailable('not found')
   if channel=='whatsapp':raise Offline('WhatsApp is not connected')
   return 'max-receipt'
  self.flow.attempt=attempt;self.flow.submit(self.key,self.data);self.flow.process(self.key);self.flow.process(self.key)
  result=self.flow.get(self.key)
  self.assertEqual(self.calls,['telegram','whatsapp','max']);self.assertEqual(result['status'],'sent')
  self.assertEqual({a['channel']:a['status'] for a in result['attempts']},
                   {'telegram':'unavailable','whatsapp':'offline','max':'sent'})
 def test_offline_channel_is_never_reported_as_unreachable_contact(self):
  def attempt(channel,*a):
   self.calls.append(channel)
   raise Offline('WhatsApp is not connected') if channel=='whatsapp' else Unavailable('not found')
  self.flow.attempt=attempt;self.flow.submit(self.key,self.data);self.flow.process(self.key);self.flow.process(self.key)
  result=self.flow.get(self.key)
  self.assertEqual(self.calls,['telegram','whatsapp','max']);self.assertEqual(result['status'],'review')
  self.assertIn('channel offline: whatsapp',result['error'])
 def test_offline_attempt_is_skipped_after_restart(self):
  self.flow.submit(self.key,self.data);self.flow.update(self.key,status='recorded',opening='Prepared')
  with self.flow.db() as db:
   db.execute("INSERT INTO attempts VALUES (?,'telegram','unavailable','')",(self.key,))
   db.execute("INSERT INTO attempts VALUES (?,'whatsapp','offline','')",(self.key,))
  if self.flow.crm:self.flow.update(self.key,status='queued')
  other=Flow(self.path,self.flow.crm,lambda p:'hi',self.attempt);other.process(self.key)
  self.assertEqual([c[0] for c in self.calls],['max']);self.assertEqual(other.get(self.key)['status'],'sent')
 def test_uncertain_send_stops_without_fallback(self):
  def attempt(channel,*a):self.calls.append(channel);raise TimeoutError()
  self.flow.attempt=attempt;self.flow.submit(self.key,self.data);self.flow.process(self.key)
  self.assertEqual(self.calls,['telegram']);self.assertEqual(self.flow.get(self.key)['status'],'review')
 def test_crash_while_sending_never_auto_resends(self):
  self.flow.submit(self.key,self.data);self.flow.update(self.key,status='sending')
  other=Flow(self.path,self.crm,lambda p:'hi',self.attempt);other.process(self.key)
  self.assertEqual(other.get(self.key)['status'],'review');self.assertFalse(self.calls)
 def test_crm_failure_blocks_all_sends(self):
  def fail(*a):raise TimeoutError()
  self.crm.call=fail;self.flow.submit(self.key,self.data);self.flow.process(self.key)
  self.assertFalse(self.calls);self.assertEqual(self.flow.get(self.key)['status'],'review')
 def test_saved_record_identity_must_match_before_sending(self):
  self.flow.submit(self.key,self.data)
  original=self.crm.call
  def wrong(m,p):
   result=original(m,p)
   if m=='crm.deal.get':return {**result,'ORIGINATOR_ID':'something-else'}
   return result
  self.crm.call=wrong;self.flow.process(self.key);self.assertFalse(self.calls)
 def test_failed_crm_sync_after_send_never_resends(self):
  self.crm.fail_update=True;self.flow.submit(self.key,self.data);self.flow.process(self.key);self.flow.process(self.key)
  self.assertEqual(len(self.calls),1);self.assertEqual(self.flow.get(self.key)['status'],'sent')
 def test_record_only_check_never_sends_or_generates(self):
  self.flow.generate=lambda p:self.fail('must not generate')
  self.flow.submit(self.key,self.data,send=False);self.flow.process(self.key)
  self.assertEqual(self.flow.get(self.key)['status'],'saved');self.assertFalse(self.calls)
 def test_validation_and_submission_conflict(self):
  self.assertEqual(validate({**self.data,'phone':'+1 (202) 555-0123'})['phone'],'+12025550123')
  with self.assertRaises(ValueError):validate({**self.data,'phone':'12025550123'})
  self.flow.submit(self.key,self.data)
  with self.assertRaises(ValueError):self.flow.submit(self.key,{**self.data,'inquiry':'Other'})
class WithoutCRMTests(Tests):
 def setUp(self):
  super().setUp()
  self.flow=Flow(self.path,None,lambda p:'Здравствуйте! Это тест.',self.attempt)
 def test_repeated_submission_and_process_send_once(self):
  self.flow.submit(self.key,self.data);self.flow.submit(self.key,self.data)
  self.flow.process(self.key);self.flow.process(self.key)
  self.assertEqual(len(self.calls),1);self.assertFalse(self.crm.calls)
  result=self.flow.get(self.key)
  self.assertEqual(result['status'],'sent');self.assertIsNone(result['deal_id'])
  self.assertEqual(result['receipt'],'receipt')
 def test_crm_failure_blocks_all_sends(self):
  # Disabling CRM lets first contact proceed even when the CRM is inaccessible.
  self.crm.call=lambda *a:self.fail('CRM must not be used')
  self.flow.submit(self.key,self.data);self.flow.process(self.key)
  self.assertEqual(self.flow.get(self.key)['status'],'sent');self.assertEqual(len(self.calls),1)
 def test_saved_record_identity_must_match_before_sending(self):
  # Old CRM record IDs are inert in local-only mode.
  self.flow.submit(self.key,self.data);self.flow.update(self.key,deal_id=12345)
  self.flow.process(self.key)
  self.assertEqual(self.flow.get(self.key)['status'],'sent');self.assertFalse(self.crm.calls)
 def test_failed_crm_sync_after_send_never_resends(self):
  self.flow.submit(self.key,self.data);self.flow.process(self.key)
  other=Flow(self.path,None,lambda p:self.fail('must not generate twice'),self.attempt)
  other.process(self.key);self.assertEqual(len(self.calls),1);self.assertFalse(self.crm.calls)
 def test_crash_while_sending_never_auto_resends(self):
  self.flow.submit(self.key,self.data);self.flow.update(self.key,status='sending')
  other=Flow(self.path,None,lambda p:'hi',self.attempt);other.process(self.key)
  self.assertEqual(other.get(self.key)['status'],'review');self.assertFalse(self.calls)
 def test_failed_generation_is_recorded_without_contacting_any_channel(self):
  def fail(*a):raise TimeoutError()
  self.flow.generate=fail;self.flow.submit(self.key,self.data);self.flow.process(self.key)
  self.assertEqual(self.flow.get(self.key)['status'],'review');self.assertFalse(self.calls)
 def test_saved_opening_survives_restart_without_regeneration(self):
  self.flow.submit(self.key,self.data)
  self.flow.update(self.key,status='recorded',opening='Previously prepared message')
  other=Flow(self.path,None,lambda p:self.fail('must use saved opening'),self.attempt)
  other.process(self.key)
  self.assertEqual(self.calls[0][2],'Previously prepared message')
  self.assertEqual(other.get(self.key)['status'],'sent');self.assertFalse(self.crm.calls)
 def test_all_channels_unavailable_without_crm(self):
  def unavailable(channel,*a):self.calls.append(channel);raise Unavailable('not found')
  self.flow.attempt=unavailable;self.flow.submit(self.key,self.data);self.flow.process(self.key)
  self.assertEqual(self.flow.get(self.key)['status'],'unavailable')
  self.assertEqual(self.calls,['telegram','whatsapp','max']);self.assertFalse(self.crm.calls)

class WhatsAppOfflineTests(unittest.TestCase):
 def run_attempt(self,lookup,send=None):
  import channels
  # Both network functions are fakes; a failed lookup must never reach send.
  with patch.object(channels.server,'call',side_effect=lookup) as call,\
       patch.object(channels.server,'send',side_effect=send) as sender:
   try:return channels.attempt('whatsapp','+12025550123','hi','key')
   finally:self.sends=sender.call_count
 def test_definite_disconnection_is_offline_and_sends_nothing(self):
  for error in (URLError(ConnectionRefusedError()),HTTPError('http://x',503,'Not connected',None,None),ConnectionResetError()):
   with self.subTest(error=error),self.assertRaises(Offline):self.run_attempt(error)
   self.assertEqual(self.sends,0)
 def test_ambiguous_lookup_still_stops_for_review(self):
  for error in (TimeoutError(),URLError(TimeoutError()),HTTPError('http://x',502,'Lookup uncertain',None,None)):
   with self.subTest(error=error),self.assertRaises(Exception) as raised:self.run_attempt(error)
   self.assertNotIsInstance(raised.exception,Unavailable);self.assertEqual(self.sends,0)
  with self.assertRaises(Uncertain):self.run_attempt([{}])
 def test_failed_reconnect_before_send_is_offline(self):
  import channels
  with self.assertRaises(Offline):self.run_attempt([{'exists':True}],channels.server.NotConnected('WhatsApp not connected'))
 def test_failure_during_send_is_never_offline(self):
  for error in (ConnectionResetError(),URLError(ConnectionRefusedError()),HTTPError('http://x',500,'error',None,None),TimeoutError()):
   with self.subTest(error=error),self.assertRaises(Exception) as raised:self.run_attempt([{'exists':True}],error)
   self.assertNotIsInstance(raised.exception,Unavailable)

if __name__=='__main__':unittest.main()
