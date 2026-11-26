"""Prepare ordinary, metadata-free JPEGs without modifying catalogue originals."""
import io
import math
import warnings
from PIL import Image, ImageOps


class PhotoAlbumRejected(Exception):
    """The album is known not to have been sent; a text fallback is safe."""


def prepare_photo(path):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(path) as original:
                # MPO files can have a .jpg suffix. Send the primary image only.
                original.seek(0)
                image = ImageOps.exif_transpose(original)
                image.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
                rgba = image.convert('RGBA')
                width, height = rgba.size
                # Pad extreme aspect ratios instead of cropping product details.
                canvas = Image.new('RGB', (max(width, math.ceil(height / 20)),
                                          max(height, math.ceil(width / 20))), 'white')
                canvas.paste(rgba, ((canvas.width-width)//2, (canvas.height-height)//2), rgba)
                result = io.BytesIO()
                canvas.save(result, format='JPEG', quality=90, optimize=True)
                if result.tell() > 8 * 1024 * 1024:
                    raise ValueError('Prepared photo is too large')
                result.seek(0)
                result.name = 'product.jpg'
                return result
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise PhotoAlbumRejected('Product photo could not be prepared') from exc
