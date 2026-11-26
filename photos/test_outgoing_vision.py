from contextlib import contextmanager
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'telegram-chip/agent'))
import product_photos as lib
from bridge import CodexChat

class OutgoingVisionTests(unittest.TestCase):
    def test_exact_ordered_files_are_inspected_and_not_treated_as_uploads(self):
        model=CodexChat({})
        photos=[{'path':'/a.jpg','tags':['mats']},{'path':'/b.jpg','tags':['mats','3d']}]
        result={'reply':'Examples','image_description':'Photo 1: flat mat. Photo 2: raised sides.'}
        with patch.object(model,'reply',return_value=result) as reply:
            self.assertEqual(model.inspect_outgoing(photos),result)
        self.assertEqual(reply.call_args.kwargs['images'],['/a.jpg','/b.jpg'])
        self.assertTrue(reply.call_args.kwargs['outgoing_images'])
        self.assertIn('stitching thread', reply.call_args.kwargs['tool_result'])
    def test_numbered_notes_survive_serialization_without_local_paths(self):
        photos=[{'path':'/secret/a.jpg','tags':['mats']},{'path':'/secret/b.jpg','tags':['mats','3d']}]
        envelope=lib.pack_reply('Examples',photos,visual_notes='Photo 1: flat mat. Photo 2: raised sides.')
        restored=lib.history_text(envelope)
        self.assertIn('Photo 1: flat mat',restored)
        self.assertIn('Photo 2: raised sides',restored)
        self.assertNotIn('/secret',restored)


    def context(self):
        return {
            'albums': {
                '20': {'caption': 'Recent bag', 'photos': [{'path': '/cached/bag.jpg', 'tags': ['bag']}]},
                '10': {'caption': 'Older mats', 'photos': [
                    {'path': '/cached/mat1.jpg', 'tags': ['mats']},
                    {'path': '/cached/mat2.jpg', 'tags': ['mats', '3d']},
                ]},
            },
            'quoted_photo': {'album_id': '10', 'photo_number': 2},
        }

    def test_model_selects_exact_photo_from_older_album_without_resending(self):
        model = CodexChat({'product_photos_enabled': True})
        answers = [
            {'reply': 'draft', 'photo_tags': [], 'photo_review': [{'album_id': '10', 'photo_numbers': [2]}]},
            {'reply': 'На фото видны борта.', 'photo_tags': ['mats'], 'image_description': 'Raised sides.'},
        ]
        with patch.object(model, 'reply', side_effect=answers) as reply, patch.object(lib, 'unpack_reply'), \
                patch.object(lib.DropboxPhotos, 'prepare') as prepare:
            result = model.reply_for_contact([], 'А это точно закрывает по краям?', 'telegram', 0,
                                             photo_context=self.context())
        self.assertEqual(result, 'На фото видны борта.')
        self.assertEqual(reply.call_count, 2)
        self.assertIn('Older mats', reply.call_args_list[0].kwargs['tool_result'])
        self.assertEqual(reply.call_args.kwargs['images'], ['/cached/mat2.jpg'])
        self.assertIn('stitching thread', reply.call_args.kwargs['tool_result'])
        prepare.assert_not_called()

    def test_unrelated_message_does_not_open_photos(self):
        model = CodexChat({'product_photos_enabled': True})
        with patch.object(model, 'reply', return_value={'reply': 'Пожалуйста!', 'photo_tags': [], 'photo_review': []}) as reply, \
                patch.object(model, 'open_photo_review') as open_review:
            result = model.reply_for_contact([], 'Спасибо', 'telegram', 0, photo_context=self.context())
        self.assertEqual(result, 'Пожалуйста!')
        reply.assert_called_once()
        open_review.assert_not_called()

    def test_missing_file_does_not_pretend_to_see_photo(self):
        model = CodexChat({'product_photos_enabled': True})
        answers = [
            {'reply': 'draft', 'photo_tags': [], 'photo_review': [{'album_id': '10', 'photo_numbers': [1]}]},
            'Пришлите фото ещё раз.',
        ]
        with patch.object(model, 'reply', side_effect=answers) as reply:
            result = model.reply_for_contact([], 'Что это?', 'telegram', 0, photo_context=self.context())
        self.assertEqual(result, 'Пришлите фото ещё раз.')
        self.assertIsNone(reply.call_args.kwargs['images'])
        self.assertIn('Do not make claims', reply.call_args.kwargs['tool_result'])

    def test_expired_legacy_album_cache_reopens_exact_telegram_item(self):
        context = self.context()
        context['albums']['10']['legacy'] = True
        opened = []
        @contextmanager
        def load(mid):
            opened.append(mid)
            yield f'/downloaded/{mid}.jpg'
        context['load_telegram_photo'] = load
        context['legacy_album_ids'] = lambda anchor, count: [9, 10]
        model = CodexChat({'product_photos_enabled': True})
        answers = [
            {'reply': 'draft', 'photo_tags': [], 'photo_review': [{'album_id': '10', 'photo_numbers': [1]}]},
            {'reply': 'Это первый коврик.', 'photo_tags': [], 'image_description': 'Mat.'},
        ]
        with patch.object(model, 'reply', side_effect=answers) as reply:
            model.reply_for_contact([], 'Что на первом?', 'telegram', 0, photo_context=context)
        self.assertEqual(opened, [9])
        self.assertEqual(reply.call_args.kwargs['images'], ['/downloaded/9.jpg'])

    def test_album_not_in_this_chat_is_rejected_without_loading_any_file(self):
        model = CodexChat({'product_photos_enabled': True})
        answers = [
            {'reply': 'draft', 'photo_tags': [], 'photo_review': [{'album_id': '99'}]},
            'Уточните, пожалуйста, о каком фото речь.',
        ]
        with patch.object(model, 'reply', side_effect=answers) as reply, patch.object(lib, 'unpack_reply') as load:
            model.reply_for_contact([], 'А там что?', 'telegram', 0, photo_context=self.context())
        self.assertIsNone(reply.call_args.kwargs['images'])
        load.assert_not_called()


    def test_empty_text_is_only_valid_for_a_pending_review(self):
        with TemporaryDirectory() as tmp:
            memory = Path(tmp) / 'identity.md'
            memory.write_text('Test identity')
            model = CodexChat({'memory_file': str(memory), 'workspace': tmp, 'model': 'test'})
            decision = {'reply': '', 'photo_tags': [], 'photo_review': [{'album_id': '10'}]}
            output = SimpleNamespace(returncode=0, stdout='\n'.join(map(json.dumps, [
                {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(decision)}},
                {'type': 'turn.completed'},
            ])))
            with patch('bridge.subprocess.run', return_value=output):
                self.assertEqual(model.reply([], 'Question', product_mode=True, allow_photo_review=True), decision)
                with self.assertRaises(ValueError):
                    model.reply([], 'Question', product_mode=True)
