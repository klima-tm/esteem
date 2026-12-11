"""Client upgrade: real category selection and safe failure behavior, without sends."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace
from test_product_photos import FakeDropbox, asset
import product_photos as lib
from bridge import CodexChat, Bridge

class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
    def test_introduction_has_two_mats_trunk_bag_and_carbon_key_for_same_car(self):
        tags=[['mats'],['mats'],['trunk'],['bag'],['keycase','carbon'],
              ['keycase'],['bag','audi'],['mats','ai']]
        files=[asset(n,tags=t+([] if 'audi' in t else ['mercedes','gls'])) for n,t in enumerate(tags)]
        fake=FakeDropbox(self.root,files)
        result=lib.prepare_request(fake,['mats','mercedes','gls'],'introduction',5)
        self.assertEqual([p['id'] for p in result['photos']],['id:0','id:1','id:2','id:3','id:4'])
        self.assertFalse(result['missing']);self.assertFalse(result['unavailable'])
        self.assertTrue(all({'mercedes','gls'}<=set(p['tags']) for p in result['photos']))
    def test_incomplete_intro_does_not_replace_missing_categories_or_car(self):
        fake=FakeDropbox(self.root,[asset(1,tags=['mats','bmw','x5']),asset(2,tags=['bag','audi'])])
        result=lib.prepare_request(fake,['mats','bmw','x5'],'introduction',5)
        self.assertEqual(len(result['photos']),1)
        self.assertEqual(len(result['missing']),4)
        self.assertFalse(result['needs_mockup'])
    def test_intro_bag_and_keycase_fall_back_to_make_tag_only(self):
        files=[asset(1,tags=['mats','bmw','x5']),asset(2,tags=['mats','bmw','x5']),asset(3,tags=['trunk','bmw','x5']),
               asset(4,tags=['bag','audi']),asset(5,tags=['bag','bmw']),
               asset(6,tags=['keycase','bmw']),asset(7,tags=['keycase','carbon','bmw'])]
        fake=FakeDropbox(self.root,files)
        result=lib.prepare_request(fake,['mats','bmw','x5'],'introduction',5)
        self.assertEqual(sorted(p['id'] for p in result['photos']),['id:1','id:2','id:3','id:5','id:7'])
        self.assertFalse(result['missing'])
    def test_intro_uses_nearest_model_before_make_and_reports_it(self):
        files=[asset(1,'m1',['mats','bmw','x5','x6','x7']),asset(2,'m2',['mats','bmw','x5','x7']),
               asset(3,'t1',['trunk','bmw','x5']),
               asset(4,'b1',['bag','bmw','3series']),asset(5,'b2',['bag','bmw','x7']),
               asset(6,'k1',['keycase','carbon','bmw','x6']),asset(7,'k2',['keycase','carbon','bmw'])]
        fake=FakeDropbox(self.root,files)
        result=lib.prepare_request(fake,['mats','bmw','x5'],'introduction',5)
        self.assertEqual(sorted(p['id'] for p in result['photos']),['id:1','id:2','id:3','id:5','id:6'])
        used=[s['used'] for s in result['substitutions']]
        self.assertEqual(used,[['bag','bmw','x7'],['keycase','carbon','bmw','x6']])
    def test_intro_fills_missing_mats_from_make_without_repeating_a_product(self):
        files=[asset(1,'same',['mats','landrover','range_rover']),asset(2,'same',['mats','landrover','range_rover']),
               asset(3,'other',['mats','landrover','defender'])]
        fake=FakeDropbox(self.root,files)
        result=lib.prepare_request(fake,['mats','landrover','range_rover'],'introduction',5)
        mats=[p['id'] for p in result['photos'] if 'mats' in p['tags']]
        self.assertEqual(len(mats),2);self.assertIn('id:3',mats)
    def test_selected_examples_keep_all_constraints_and_distinct_products(self):
        selected=['mats','3d','leather','black','mercedes','gls']
        files=[asset(1,'same',selected),asset(2,'same',selected),asset(3,'second',selected),
               asset(4,'third',selected),asset(5,tags=['mats','2d','leather','black','mercedes','gls'])]
        result=lib.prepare_request(FakeDropbox(self.root,files),selected,'selection',5)
        self.assertEqual([p['id'] for p in result['photos']],['id:1','id:3','id:4'])
    def test_selected_shortage_never_pads_with_other_angles(self):
        tags=['mats','2d','velour','black']
        result=lib.prepare_request(FakeDropbox(self.root,[asset(1,'same',tags),asset(2,'same',tags)]),tags,'selection')
        self.assertEqual(len(result['photos']),1)
    def test_no_matches_requests_mockup_but_technical_error_does_not(self):
        tags=['mats','3d','wool','blue']
        empty=lib.prepare_request(FakeDropbox(self.root,[]),tags,'selection')
        self.assertTrue(empty['needs_mockup'])
        broken=Mock();broken.prepare.side_effect=lib.PhotoError('offline')
        failed=lib.prepare_request(broken,tags,'selection')
        self.assertFalse(failed['needs_mockup']);self.assertTrue(failed['unavailable'])
    def test_already_shown_examples_are_not_mistaken_for_an_empty_catalog(self):
        tags=['mats','3d','velour','black']
        fake=FakeDropbox(self.root,[asset(1,tags=tags)])
        result=lib.prepare_request(fake,tags,'selection',exclude_ids=['id:1'])
        self.assertTrue(result['exhausted']);self.assertFalse(result['needs_mockup'])
        self.assertEqual(result['photos'],[])
    def test_explicit_natural_and_exotic_materials_never_reach_cache(self):
        files=[asset(1,tags=['mats','leather','exotic']),asset(2,tags=['mats','leather']),
               {**asset(3,tags=['mats','leather']),'path_display':'/Products Esteem/Натуральная кожа/3.jpg'}]
        fake=FakeDropbox(self.root,files)
        self.assertEqual([p['id'] for p in fake.prepare(['mats','leather'])],['id:2'])
        with self.assertRaises(lib.PhotoError):fake.download(files[0],['mats','leather'])
        with self.assertRaises(lib.PhotoError):lib.clean_tags(['mats','exotic'])
        with self.assertRaises(lib.PhotoError):lib.clean_tags(['trunk','exotic'])
    def test_exotic_leather_keycases_remain_available(self):
        files=[asset(1,tags=['keycase','exotic']),
               {**asset(2,tags=['keycase','leather']),'path_display':'/Products Esteem/Натуральная кожа/2.jpg'}]
        fake=FakeDropbox(self.root,files)
        self.assertEqual(lib.clean_tags(['keycase','exotic']),['keycase','exotic'])
        self.assertEqual(sorted(p['id'] for p in fake.prepare(['keycase'],count=2)),['id:1','id:2'])
    def test_missing_model_and_incomplete_selection_are_not_broad_searches(self):
        fake=Mock()
        for tags,purpose in [(['mats'],'introduction'),(['mats','mercedes','black'],'introduction'),
                             (['mats','velour'],'selection')]:
            with self.subTest(tags=tags),self.assertRaises(lib.PhotoError):lib.prepare_request(fake,tags,purpose)
        fake.prepare.assert_not_called()
    def test_no_selected_examples_actually_calls_existing_handoff(self):
        model=CodexChat({'product_photos_enabled':True,'handoff_enabled':True})
        state={'context':[],'consultations':[],'departments':{'senior':'старший менеджер'}}
        handoff=SimpleNamespace(state=Mock(return_value=state),call=Mock(return_value={'notified':True}))
        decision={'reply':'Подбираю','photo_tags':['mats','3d','velour','black'],'photo_purpose':'selection'}
        with patch('bridge.handoff_module',return_value=handoff),patch.object(lib.DropboxPhotos,'prepare',return_value=[]), \
             patch.object(model,'reply',side_effect=[decision,'Уточню макеты у менеджера']):
            answer=model.reply_for_contact([],'Хочу такие варианты','telegram',9,
                photo_context={'handoff_chat':'9','handoff_source':'12'})
        self.assertIn('макеты',answer)
        self.assertEqual(handoff.call.call_count,1)
        self.assertEqual(handoff.call.call_args.args[0],'/request')
        self.assertIn('индивидуальные макеты',handoff.call.call_args.args[1]['question'])
    def test_whatsapp_continuity_contains_only_confirmed_lead_for_same_recipient(self):
        path=self.root/'leads.db'
        raw=lib.pack_reply('Примеры BMW X5',[{'id':'one','path':'/private/cache.jpg','tags':['mats','bmw','x5']}])
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE jobs(payload TEXT,opening TEXT,channel TEXT,status TEXT,created REAL)')
            for phone,status in [('+12025550123','sent'),('+12025550124','review')]:
                db.execute('INSERT INTO jobs VALUES(?,?,?,?,?)',
                    (json.dumps({'phone':phone,'name':'Тест','inquiry':'BMW X5'}),raw,'whatsapp',status,1000))
        context=lib.lead_opening_context('whatsapp','12025550123@s.whatsapp.net',path)
        self.assertIn('bmw',str(context));self.assertNotIn('/private',str(context))
        self.assertIsNone(lib.lead_opening_context('whatsapp','12025550124@s.whatsapp.net',path))
        self.assertIsNone(lib.lead_opening_context('whatsapp','12025550123@lid',path))
    def test_opening_receipts_survive_restart_and_respect_chat_and_reset(self):
        cfg={'state_db':str(self.root/'worker.db'),'allowed_chat_id':11,'expected_sender_id':22,
             'first_contact_receipts_db':str(self.root/'funnel.db')}
        worker=Bridge(cfg,None,None,clock=lambda:1000);self.addCleanup(worker.db.close)
        packed=lib.pack_reply('Примеры',[{'id':'one','path':'/expired.jpg','tags':['mats','bmw']}],search_tags=['mats','bmw'])
        with sqlite3.connect(cfg['first_contact_receipts_db']) as db:
            db.execute('CREATE TABLE requests(id TEXT,payload TEXT,status TEXT,result TEXT)')
            for i,chat,status in [(50,11,'sent'),(55,33,'sent'),(60,11,'uncertain')]:
                db.execute('INSERT INTO requests VALUES(?,?,?,?)',(str(i),json.dumps(['+12025550123',packed]),status,
                    json.dumps({'recipient_id':chat,'message_id':i,'message_ids':[i]})))
        self.assertEqual(worker.photo_selection_context(11,70)['exclude_ids'],['one'])
        context=worker.photo_review_context(11,70,50)
        self.assertEqual(context['quoted_photo'],{'album_id':'50','photo_number':1})
        self.assertEqual(list(context['albums']),['50'])
        worker.reset_conversation(11,70,1001)
        self.assertEqual(worker.photo_selection_context(11,80)['exclude_ids'],[])
        self.assertFalse(worker.photo_review_context(11,80)['albums'])

if __name__=='__main__':unittest.main()
