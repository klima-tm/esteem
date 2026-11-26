import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from PIL import Image
from photo_upload import prepare_photo, PhotoAlbumRejected

class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'photo.jpg'

    def test_mpo_disguised_as_jpeg_becomes_single_plain_jpeg(self):
        Image.new('RGB',(64,32),'red').save(self.path,format='MPO',save_all=True,
            append_images=[Image.new('RGB',(64,32),'blue')])
        original=self.path.read_bytes()
        with Image.open(self.path) as source:self.assertEqual(source.format,'MPO')
        with prepare_photo(self.path) as result, Image.open(result) as image:
            self.assertEqual(image.format,'JPEG')
            self.assertEqual(getattr(image,'n_frames',1),1)
            self.assertGreater(image.getpixel((10,10))[0],240)
            self.assertEqual(len(image.getexif()),0)
        self.assertEqual(self.path.read_bytes(),original)

    def test_orientation_is_applied_before_metadata_is_removed(self):
        exif=Image.Exif();exif[274]=6
        Image.new('RGB',(80,40),'red').save(self.path,exif=exif)
        with prepare_photo(self.path) as result, Image.open(result) as image:
            self.assertEqual(image.size,(40,80));self.assertEqual(len(image.getexif()),0)

    def test_transparency_resize_and_extreme_ratio(self):
        Image.new('RGBA',(6000,10),(0,0,0,0)).save(self.path,format='PNG')
        with prepare_photo(self.path) as result, Image.open(result) as image:
            self.assertEqual(image.mode,'RGB');self.assertLessEqual(max(image.size),2560)
            self.assertLessEqual(image.width/image.height,20)
            self.assertEqual(image.getpixel((100,50)),(255,255,255))

    def test_cmyk_is_converted(self):
        Image.new('CMYK',(50,50)).save(self.path)
        with prepare_photo(self.path) as result, Image.open(result) as image:self.assertEqual(image.mode,'RGB')

    def test_truncated_image_is_rejected(self):
        Image.new('RGB',(100,100)).save(self.path)
        self.path.write_bytes(self.path.read_bytes()[:100])
        with self.assertRaises(PhotoAlbumRejected):prepare_photo(self.path)
