from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from product_videos import (DropboxVideos, VideoError, cache_approved, history_text,
                            sample_frames, video_details)
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'telegram-chip/agent'))
from bridge import Chip, CodexChat, VIDEO_PREFIX, VIDEO_UNAVAILABLE


class VideoTests(unittest.TestCase):
    def test_mp4_validation_and_frame_extraction(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            path = folder/'test.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=320x180:r=12',
                            '-t','2','-c:v','libx264','-threads','1',str(path)],check=True,timeout=10)
            details = video_details(path)
            self.assertAlmostEqual(details['duration'],2)
            frames = sample_frames(path,details,folder)
            self.assertEqual(len(frames),8)
            self.assertGreater(len({frame.read_bytes() for frame in frames}), 4)
            expected = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(cache_approved(path,folder),expected)
            self.assertTrue((folder/'video-cache'/f'{expected}.mp4').is_file())

    def test_corrupt_mp4_rejected(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)/'broken.mp4'
            path.write_bytes(b'not a video')
            with self.assertRaises(VideoError):
                video_details(path)

    def test_video_candidates_use_tagged_video_then_same_folder(self):
        library = DropboxVideos()
        def asset(mid, name):
            return {'.tag':'file','id':mid,'name':name,
                    'path_display':'/Products Esteem/sets/Touareg/'+name,'size':1024}
        tagged, sibling, photo = asset('1','direct.mp4'), asset('2','related.mp4'), asset('3','hero.jpg')
        library.search = Mock(side_effect=[[tagged],[photo]])
        library.rpc = Mock(return_value={'entries':[tagged,sibling]})
        self.assertEqual(list(library.candidates(['mats','touareg'])),[(tagged,None),(sibling,'3')])
        self.assertEqual(library.rpc.call_args.args[1]['path'],'/Products Esteem/sets/Touareg')

    def test_excluded_video_tag_overrides_its_tagged_folder(self):
        library = DropboxVideos()
        sibling = {'.tag':'file','id':'video','name':'clip.mp4','path_display':'/Products Esteem/test/clip.mp4',
                   'size':100,'rev':'rev1'}
        anchor = {'.tag':'file','id':'photo','path_display':'/Products Esteem/test/hero.jpg'}
        library.rpc = Mock(side_effect=[sibling,anchor])
        library.tags_for = Mock(return_value={sibling['path_display'].lower():{'ai'},
                                               anchor['path_display'].lower():{'mats','touareg'}})
        library.opener = Mock()
        with self.assertRaises(VideoError):
            library.download_candidate(sibling,'photo',['mats','touareg'],Path('/unused'))
        library.opener.assert_not_called()

    def test_video_only_sent_after_pixel_review_approval(self):
        model = CodexChat({})
        library = SimpleNamespace(candidates=lambda *args: iter([('wrong',None),('correct',None)]),state='/cache')
        details = {'duration':2.0,'width':320,'height':180}

        @contextmanager
        def candidate(lib, asset, anchor, tags):
            yield asset, Path('/unused'), details, [asset+'.jpg']

        verdicts = [{'approved':False},{'approved':True,'caption':'Вот видео'}]
        with patch('product_videos.DropboxVideos',return_value=library), \
             patch('product_videos.review_candidate',side_effect=candidate), \
             patch('product_videos.cache_approved',return_value='f'*64) as cache, \
             patch.object(model,'review_video',side_effect=verdicts) as review:
            reply = model.prepare_video_reply(['mats','touareg'],[],'Хочу видео',None,'')
            self.assertTrue(reply.startswith(VIDEO_PREFIX))
            self.assertEqual(json.loads(reply[len(VIDEO_PREFIX):])['asset_id'],'correct')
            self.assertEqual([call.args[-1] for call in review.call_args_list],[['wrong.jpg'],['correct.jpg']])
            cache.assert_called_once()
            self.assertEqual(history_text(reply),'Вот видео\n[Product video attached]')
        with patch('product_videos.DropboxVideos',return_value=library), \
             patch('product_videos.review_candidate',side_effect=candidate), \
             patch('product_videos.cache_approved') as cache, \
             patch.object(model,'review_video',return_value={'approved':False}):
            self.assertEqual(model.prepare_video_reply(['mats','touareg'],[],'Хочу видео',None,''),VIDEO_UNAVAILABLE)
            cache.assert_not_called()

    def test_prepared_video_targets_the_original_chat_and_message(self):
        chip = Chip('http://localhost')
        payload = VIDEO_PREFIX+json.dumps({'digest':'a'*64,'text':'Видео','asset_id':'1',
                   'details':{'width':320,'height':180,'duration':4}})
        with patch.object(chip,'call',return_value='{"message_id":13}') as call:
            self.assertEqual(chip.send(10,11,payload),13)
        self.assertEqual(call.call_args.args[0],'/messages/send-product-video')
        self.assertEqual(call.call_args.args[1]['chat_id'],10)
        self.assertEqual(call.call_args.args[1]['reply_to'],11)
