import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import test_bridge as helpers
from test_bridge import message
from bridge import Chip, PhotoAlbumRejected, ALBUM_FAILURE

class AlbumContractTests(unittest.TestCase):
    def test_only_explicit_no_delivery_allows_fallback(self):
        reply='\x1eESTEEM_PHOTOS_V1:'+json.dumps({'text':'Examples','photos':[{'path':'/tmp/example.jpg','id':'example','tags':[]}]})
        for code,detail,expected in [
            (422,{'code':'photo_album_rejected','sent':False},PhotoAlbumRejected),
            (422,{'code':'photo_album_rejected','sent':True},HTTPError),
            (422,[],HTTPError),(500,{'code':'photo_album_rejected','sent':False},HTTPError)]:
            error=HTTPError('http://localhost',code,'error',{},io.BytesIO(json.dumps({'detail':detail}).encode()))
            with patch('bridge.product_photos_module') as photos,patch.object(Chip,'call',side_effect=error),self.assertRaises(expected):
                photos.return_value.unpack_reply.return_value=('Examples',[{'path':'/tmp/example.jpg'}])
                Chip('http://localhost').send(11,1,reply)

class AlbumRecoveryTests(unittest.TestCase):
    create_worker=helpers.BridgeTests.create_worker
    feed=helpers.BridgeTests.feed
    status=helpers.BridgeTests.status
    def setUp(self):helpers.BridgeTests.setUp(self)

    def test_rejection_persists_text_fallback_survives_restart_and_sends_once(self):
        original_send=self.chip.send
        self.chip.send=lambda *args:(_ for _ in ()).throw(PhotoAlbumRejected())
        self.feed([message(1)]);self.worker.tick()
        self.assertEqual(self.status(1),'generated')
        self.assertEqual(self.chip.sent,[])
        self.worker=self.create_worker();self.chip.send=original_send
        self.worker.tick();self.worker.tick()
        self.assertEqual(self.chip.sent,[(11,1,ALBUM_FAILURE)])
        self.assertEqual(len(self.model.calls),1)
        self.assertEqual(self.status(1),'sent')
        self.assertEqual(self.worker.history(11)[-1]['text'],ALBUM_FAILURE)

    def test_uncertain_fallback_send_is_not_duplicated(self):
        original_send=self.chip.send
        self.chip.send=lambda *args:(_ for _ in ()).throw(PhotoAlbumRejected())
        self.feed([message(1)]);self.worker.tick()
        self.chip.send=original_send;self.chip.send_error=True
        self.worker.tick();self.assertEqual(self.status(1),'uncertain')
        self.worker=self.create_worker();self.chip.send_error=False;self.worker.tick()
        self.assertEqual(len(self.chip.sent),1)
