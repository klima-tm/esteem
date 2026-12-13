"""Local copy of the Dropbox tags, so choosing photos does not page through Dropbox search.

A systemd timer rebuilds it. Every chosen photo is still re-checked in Dropbox before it is sent.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

from product_photos import INDEX_NAME, ROOT, DropboxPhotos, PhotoError, in_root

KEPT = ('.tag', 'id', 'name', 'path_display', 'is_downloadable', 'size')
EXTENSIONS = {'.jpg', '.jpeg', '.png', '.mp4'}


def retry(call, *args):
    for delay in (2, 10, 30, None):
        try:
            return call(*args)
        except PhotoError:
            if delay is None:
                raise
            time.sleep(delay)


def build(library, workers=3):
    files, page = [], retry(library.rpc, 'files/list_folder', {'path': ROOT, 'recursive': True, 'limit': 2000})
    while True:
        files += [{k: entry[k] for k in KEPT if k in entry} for entry in page['entries']
                  if entry.get('.tag') == 'file' and in_root(entry.get('path_display'))
                  and Path(entry['name']).suffix.lower() in EXTENSIONS]
        if not page.get('has_more'):
            break
        page = retry(library.rpc, 'files/list_folder/continue', {'cursor': page['cursor']})
    batches = [files[i:i+100] for i in range(0, len(files), 100)]
    with ThreadPoolExecutor(workers) as pool:
        for batch, tags in zip(batches, pool.map(lambda batch: retry(library.tags_for, batch), batches)):
            for entry in batch:
                entry['tags'] = sorted(tags.get(entry['path_display'].lower(), ()))
    tagged = [entry for entry in files if entry['tags']]
    if not tagged:
        raise PhotoError('Dropbox returned no tagged files')
    path = library.state / INDEX_NAME
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'root': ROOT, 'built_at': time.time(), 'files': tagged}, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(path)
    return len(files), len(tagged)


if __name__ == '__main__':
    started = time.time()
    total, tagged = build(DropboxPhotos())
    print(f'Indexed {tagged} tagged files out of {total} in {time.time() - started:.0f} s')
