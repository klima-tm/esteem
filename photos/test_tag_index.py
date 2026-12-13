import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

import product_photos as pp
import tag_index


def entry(i, folder, size=10, **extra):
    name = extra.pop('name', f'{i}.jpg')
    return {'.tag': 'file', 'id': f'id:{i}', 'name': name, 'path_display': f'{pp.ROOT}/{folder}/{name}',
            'is_downloadable': True, 'size': size, **extra}


class Library(pp.DropboxPhotos):
    def __init__(self, state, files, tags):
        super().__init__(state)
        self.files, self.tags, self.routes = files, tags, []

    def rpc(self, route, payload):
        self.routes.append(route)
        if route == 'files/list_folder':
            return {'entries': self.files[:2], 'has_more': True, 'cursor': 'next'}
        if route == 'files/list_folder/continue':
            return {'entries': self.files[2:], 'has_more': False}
        if route == 'files/tags/get':
            return {'paths_to_tags': [{'path': path, 'tags': [{'.tag': 'user_generated_tag', 'tag_text': t}
                    for t in self.tags[Path(path).name]]} for path in payload['paths']]}
        raise AssertionError(route)


class TagIndexTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        files = [entry(1, 'a'), entry(2, 'a'), entry(3, 'b', size=pp.MAX_PHOTO_BYTES + 1), entry(4, 'c'),
                 entry(5, 'd'), entry(6, 'e', name='6.txt')]
        self.tags = {'1.jpg': ['mats', 'bmw', 'x5'], '2.jpg': ['mats', 'bmw', 'x5', 'studio'],
                     '3.jpg': ['mats', 'bmw', 'x5'], '4.jpg': ['mats', 'bmw', 'x5', 'exotic'], '5.jpg': []}
        self.library = Library(self.state, files, self.tags)

    def test_search_uses_the_index_without_dropbox_requests(self):
        self.assertEqual(tag_index.build(self.library), (5, 4))
        fresh = Library(self.state, [], {})
        found = fresh.search(['mats', 'bmw', 'x5'], 5)
        # Too large, untagged and forbidden photos are left out; studio photos come first.
        self.assertEqual([m['id'] for m in found], ['id:2', 'id:1'])
        self.assertEqual([m['id'] for m in fresh.search(['mats', 'bmw', 'x5'], 5, exclude_ids=['id:2'])], ['id:1'])
        self.assertEqual(fresh.routes, [])

    def test_old_or_broken_index_is_ignored(self):
        tag_index.build(self.library)
        path = self.state / pp.INDEX_NAME
        data = json.loads(path.read_text())
        data['built_at'] = time.time() - pp.INDEX_MAX_AGE - 1
        path.write_text(json.dumps(data))
        self.assertIsNone(pp.DropboxPhotos(self.state).index())
        path.write_text('{')
        self.assertIsNone(pp.DropboxPhotos(self.state).index())

    def test_empty_result_does_not_replace_a_working_index(self):
        tag_index.build(self.library)
        with self.assertRaises(pp.PhotoError):
            tag_index.build(Library(self.state, [entry(1, 'a')], {'1.jpg': []}))
        self.assertEqual(len(pp.DropboxPhotos(self.state).index()), 4)


if __name__ == '__main__':
    unittest.main()
